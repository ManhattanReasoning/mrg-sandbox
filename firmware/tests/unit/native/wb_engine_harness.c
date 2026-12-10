/* Native harness for firmware/sw/wb_engine.h (see test_wb_engine.py).
 *
 * Plays the network side of wishbone_tcp.c against the engine: offers the
 * request bytes in chunks of at most FEED bytes (re-offering what the engine
 * did not take), hands at most SEND unsent bytes per step to a fake TCP send
 * queue (as tcp_write would, without copying), and acknowledges queued bytes
 * only once more than LAG are unacknowledged (all of them when nothing else
 * can move). It checks the ring rules on every step and that no
 * unacknowledged byte changes before its ACK -- the property zero-copy
 * sending depends on, since lwIP may retransmit those bytes from the ring.
 *
 * Fake bus (same as wb_stream_harness.c): FIFO at word 7 (1000, 1001, ...),
 * page register at word 3, a dirty bitmap at words 16..31 cleared by reading
 * (env WB_DIRTY), a 256-word window at 256..511 reading (page << 16) | i, and
 * plain read/write storage everywhere else.
 *
 * stdin:  request bytes as hex, then "FEED SEND LAG".
 * stdout: the bytes sent as hex, then "W <word> <value>" lines, then
 *         "fifo_pops=<n>". Exit 3 on a broken rule.
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static uint32_t page_reg_val, fifo_next = 1000, fifo_pops;
static uint32_t dirty_bits[16];
static uint32_t storage[512];
static unsigned write_log[200000][2];
static unsigned n_writes;

static uint32_t bus_read(uint32_t w)
{
    if (w == 7) { fifo_pops++; return fifo_next++; }
    if (w == 3) return page_reg_val;
    if (w >= 16 && w < 32) {
        uint32_t v = dirty_bits[w - 16]; dirty_bits[w - 16] = 0; return v;
    }
    if (w >= 256) return (page_reg_val << 16) | (w - 256);
    return storage[w];
}
static void bus_write(uint32_t w, uint32_t v)
{
    if (w == 3) page_reg_val = v;
    else if (w < 256) storage[w] = v;
    write_log[n_writes][0] = w; write_log[n_writes][1] = v; n_writes++;
}
#define WB_READ(w) bus_read(w)
#define WB_WRITE(w, v) bus_write((w), (v))
#define WB_REGION_WORDS 512u
#include "wb_stream.h"
#include "wb_engine.h"

static struct wb_engine eng;
static uint8_t reqs[1 << 20];
static uint8_t out[1 << 24];          /* every byte handed to "TCP", in order */
static char line[(1 << 21) + 16];

static void fail(const char *what)
{
    printf("RULE: %s (head=%u queued=%u acked=%u)\n", what, eng.head, eng.queued,
           eng.acked);
    exit(3);
}

static void check(void)
{
    if ((uint32_t)(eng.queued - eng.acked) > (uint32_t)(eng.head - eng.acked))
        fail("queued past head");
    if ((uint32_t)(eng.head - eng.acked) > WB_RING_LEN)
        fail("ring overfull");
    /* Every unacknowledged byte must still read as it was sent. */
    for (uint32_t pos = eng.acked; pos != eng.queued; pos++)
        if (eng.ring[pos & (WB_RING_LEN - 1)] != out[pos])
            fail("unacknowledged byte changed");
}

int main(void)
{
    const char *env = getenv("WB_DIRTY");
    for (int k = 0; env && *env && k < 16; k++) {
        char *end; dirty_bits[k] = (uint32_t)strtoul(env, &end, 16);
        env = (*end == ',') ? end + 1 : end;
    }
    if (scanf("%2097151s", line) != 1) return 2;
    uint32_t nreq = 0;
    for (size_t i = 0; line[2 * i] && line[2 * i + 1]; i++) {
        unsigned b; sscanf(line + 2 * i, "%2x", &b); reqs[nreq++] = (uint8_t)b;
    }
    unsigned feed, send, lag;
    if (scanf("%u %u %u", &feed, &send, &lag) != 3) return 2;

    memset(&eng, 0xA5, sizeof eng);
    wb_engine_reset(&eng);
    uint32_t fed = 0;
    for (unsigned steps = 0;; steps++) {
        if (steps > 50000000u) fail("no progress");
        int moved = 0;
        if (fed < nreq) {
            uint32_t n = nreq - fed < feed ? nreq - fed : feed;
            uint32_t took = wb_engine_accept(&eng, reqs + fed, n);
            fed += took;
            moved |= took != 0;
        }
        moved |= wb_engine_run(&eng);
        check();
        const uint8_t *p;
        uint32_t n = wb_engine_unsent(&eng, &p);
        if (n > send) n = send;
        if (n) {
            memcpy(out + eng.queued, p, n);
            wb_engine_sent(&eng, n);
            moved = 1;
        }
        uint32_t unacked = eng.queued - eng.acked;
        if (unacked > lag || (!moved && unacked)) {
            wb_engine_acked(&eng, unacked);
            moved = 1;
        }
        check();
        if (!moved) break;
    }
    if (fed != nreq) fail("request bytes left over");
    if (eng.head != eng.queued || !wb_engine_quiet(&eng)) fail("not quiet at the end");
    for (uint32_t i = 0; i < eng.queued; i++) printf("%02x", out[i]);
    printf("\n");
    for (unsigned i = 0; i < n_writes; i++) printf("W %u %u\n", write_log[i][0], write_log[i][1]);
    printf("fifo_pops=%u\n", fifo_pops);
    return 0;
}
