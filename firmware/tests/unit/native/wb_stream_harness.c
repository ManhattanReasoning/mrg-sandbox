/* Native harness for firmware/sw/wb_stream.h (see test_wb_stream.py).
 *
 * Fake bus: a FIFO register at word 7 that returns 1000, 1001, ... on each
 * read; a page register at word 3; a 256-word window at words 256..511 whose
 * word i reads as (page << 16) | i. Every bus write is logged.
 *
 * stdin: one request as hex, then the chunk sizes to fill with (bytes).
 * stdout: "words=<n>" (0 = rejected), then the body as hex, then the
 * write log "W <word> <value>" lines and "fifo_pops=<n>".
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static uint32_t page_reg_val, fifo_next = 1000, fifo_pops;
/* Dirty bitmap at words 16..31, cleared by reading (env WB_DIRTY="h,h,..."). */
static uint32_t dirty_bits[16], dirty_reads;
static unsigned write_log[100000][2];
static unsigned n_writes;

static uint32_t bus_read(uint32_t w)
{
    if (w == 7) { fifo_pops++; return fifo_next++; }
    if (w == 3) return page_reg_val;
    if (w >= 16 && w < 32) {
        uint32_t v = dirty_bits[w - 16]; dirty_bits[w - 16] = 0; dirty_reads++; return v;
    }
    if (w >= 256) return (page_reg_val << 16) | (w - 256);
    return 0xDEAD0000u | w;
}
static void bus_write(uint32_t w, uint32_t v)
{
    if (w == 3) page_reg_val = v;
    write_log[n_writes][0] = w; write_log[n_writes][1] = v; n_writes++;
}
#define WB_READ(w) bus_read(w)
#define WB_WRITE(w, v) bus_write((w), (v))
#include "wb_stream.h"

static uint8_t body[4 * 200000];

int main(void)
{
    char hex[256]; uint8_t req[64] = {0}; uint32_t len = 0;
    const char *env = getenv("WB_DIRTY");
    for (int k = 0; env && *env && k < 16; k++) {
        char *end; dirty_bits[k] = (uint32_t)strtoul(env, &end, 16);
        env = (*end == ',') ? end + 1 : end;
    }
    if (scanf("%255s", hex) != 1) return 2;
    for (size_t i = 0; hex[2 * i] && hex[2 * i + 1]; i++) {
        unsigned b; sscanf(hex + 2 * i, "%2x", &b); req[len++] = (uint8_t)b;
    }
    struct wb_stream s;
    memset(&s, 0xA5, sizeof s);
    int32_t words = wb_stream_start(&s, req, len);
    printf("words=%d\n", (int)words);
    uint32_t got = 0; unsigned chunk;
    while (words > 0 && scanf("%u", &chunk) == 1) {
        uint32_t n = wb_stream_fill(&s, body + got, chunk);
        if (n % 4 || n > chunk) { printf("bad chunk %u for %u\n", n, chunk); return 3; }
        got += n;
        if (s.kind == WB_STREAM_NONE) break;
    }
    printf("idle=%d got=%u\n", s.kind == WB_STREAM_NONE, got);
    for (uint32_t i = 0; i < got; i++) printf("%02x", body[i]);
    printf("\n");
    for (unsigned i = 0; i < n_writes; i++) printf("W %u %u\n", write_log[i][0], write_log[i][1]);
    printf("dirty_reads=%u left0=%x\n", dirty_reads, dirty_bits[0]);
    printf("fifo_pops=%u\n", fifo_pops);
    return 0;
}
