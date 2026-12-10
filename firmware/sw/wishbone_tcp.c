/*
 * wishbone_tcp.c -- generic Wishbone-over-TCP bridge firmware
 *
 * Exposes the user design's Wishbone region over TCP port 1234 using the
 * wire protocol defined in orchestrator/.../workers/protocol.py. The
 * firmware knows nothing about any particular user design: it executes
 * raw bus transactions, so a single firmware image serves every design.
 *
 * Request (big-endian):
 *   Byte 0:     opcode  (0x01 = write, 0x02 = read; write may be OR'd with
 *                        0x80 -- see OP_FLAG_FIXED_ADDR below)
 *   Bytes 1-3:  length
 *                 write: number of 32-bit data words that follow
 *                 read:  encoded in the first (and only) data word
 *   Bytes 4-7:  address (byte offset within the user region)
 *   Bytes 8+:   data    (32-bit words; write: values, read: [word count])
 *
 * Response (big-endian):
 *   Byte 0:     status  (0x00 = ok, 0x01 = error)
 *   Bytes 1-3:  length  (number of 32-bit words that follow)
 *   Bytes 4+:   data
 *
 * Errors (out-of-range address/length, unknown opcode) return status 0x01
 * with zero data words. Addresses are offsets into the user region only;
 * the rest of the SoC bus is unreachable from the network by design.
 *
 * Streamed reads (wb_stream.h): 0x82 reads one register `count` times (a
 * FIFO port), 0x03 sweeps a paged window (one request per framebuffer
 * frame), 0x04 sweeps only the pages a design's dirty bitmap marks. Same
 * response format, but the body may be up to 2^24-1 words, generated as it
 * is sent. 0x05 (OP_INFO) reports the protocol version and which of these
 * ops exist; older firmware answers it with an error (wb_engine.h).
 *
 * OP_FLAG_FIXED_ADDR (0x80, write only): every word in the burst is written
 * to the same address instead of the default one-address-per-word
 * increment. A plain burst write is for loading a register array (like a
 * RAM); a fixed-address burst is for a FIFO/push-register port, where a
 * design keeps its own internal write_idx and expects repeated writes to
 * one address -- the default incrementing burst would scatter those words
 * across whatever registers happen to sit at address+1, address+2, ...
 */

#include <stdint.h>
#include <string.h>

#include <generated/csr.h>
#include <generated/mem.h>

#include "lwip/init.h"
#include "lwip/netif.h"
#include "lwip/timeouts.h"
#include "lwip/tcp.h"
#include "lwip/ip4_addr.h"
#include "lwip/etharp.h"
#include "netif/ethernet.h"

err_t ethernetif_init(struct netif *netif);
void  ethernetif_input(struct netif *netif);
void  ethernetif_rx_stash(void);

/* ---- Network configuration --------------------------------------------- */

/*
 * Per-board static IP and MAC come from the identity ROM (see identity.h),
 * patched into the bitstream by the lab host at flash time.
 */
#include "identity.h"

struct board_identity board_identity;

#define BRIDGE_PORT  1234

/* ---- User design region and protocol engine ----------------------------- */

#define USER_REGION_WORDS  (USER_SIZE / 4)   /* 512 */

static volatile uint32_t *user_region = (volatile uint32_t *)USER_BASE;

/* Ethernet link state from phy_init() (phy.h), reported by OP_INFO. */
static uint32_t link_state;
#define WB_LINK_STATE link_state
#define WB_READ(w)      (user_region[(w)])
#define WB_WRITE(w, v)  (user_region[(w)] = (v))
#define WB_REGION_WORDS USER_REGION_WORDS
#include "wb_stream.h"
#include "wb_engine.h"

/* One engine, so one connection is served at a time (lwipopts.h has room for
 * two PCBs; the lab host keeps one connection per board). `owner` is the
 * connection the engine's state belongs to. The ring's unacknowledged bytes
 * are referenced by that connection's queued segments (zero-copy), so the
 * engine is only reset or handed to another connection when it is quiet, or
 * after aborting the owner, which frees those segments at once. */
static struct wb_engine eng;
static struct tcp_pcb *owner;

/* Received bytes the engine could not take yet (its request buffer was full):
 * kept, unacknowledged in the TCP window, and offered again as it drains. */
static struct pbuf *rx_held;
static u16_t rx_held_off;

static void drop_owner(void)
{
    owner = NULL;
    wb_engine_reset(&eng);
    if (rx_held != NULL) {
        pbuf_free(rx_held);
        rx_held = NULL;
    }
    rx_held_off = 0;
}

/* Offer held receive bytes to the engine. Returns nonzero if any were taken. */
static int take_rx(struct tcp_pcb *pcb)
{
    int took = 0;
    while (rx_held != NULL) {
        /* First pbuf of the chain with unread bytes. */
        struct pbuf *q = rx_held;
        uint32_t n = wb_engine_accept(&eng, (const uint8_t *)q->payload + rx_held_off,
                                      q->len - rx_held_off);
        if (n == 0)
            break;
        took = 1;
        tcp_recved(pcb, (u16_t)n);
        rx_held_off += (u16_t)n;
        if (rx_held_off < q->len)
            break;                             /* engine full */
        /* Free q alone: pbuf_free stops at the next pbuf once the extra
         * reference keeps it alive. (pbuf_dechain would free the rest.) */
        rx_held = q->next;
        if (rx_held != NULL)
            pbuf_ref(rx_held);
        pbuf_free(q);
        rx_held_off = 0;
    }
    return took;
}

/* ---- Moving bytes ---------------------------------------------------------
 *
 * Run requests, hand generated bytes to lwIP without copying, repeat while
 * anything moves. Called on receive, on every ACK (tcp_sent), and from the
 * poll timer as a backstop.
 */

static void pump(struct tcp_pcb *pcb)
{
    int progress;
    do {
        progress = take_rx(pcb);
        progress |= wb_engine_run(&eng);
        ethernetif_rx_stash();                 /* don't let the MAC drop ACKs */
        for (;;) {
            const uint8_t *p;
            uint32_t n = wb_engine_unsent(&eng, &p);
            if (n == 0)
                break;
            uint32_t room = tcp_sndbuf(pcb);
            if (room == 0)
                break;
            if (n > room)
                n = room;
            if (n > TCP_MSS)
                n = TCP_MSS;
            /* No TCP_WRITE_FLAG_COPY: lwIP references the ring, which stays
             * untouched until the peer acknowledges it (wb_engine.h). */
            if (tcp_write(pcb, p, (u16_t)n, 0) != ERR_OK)
                break;                         /* out of segments: next ACK */
            wb_engine_sent(&eng, n);
            progress = 1;
        }
    } while (progress);
    tcp_output(pcb);
}

/* ---- TCP callbacks -------------------------------------------------------- */

/* Close a connection, or abort it if lwIP still holds ring bytes for it
 * (a graceful close would keep sending them after the ring is reused).
 * Returns ERR_ABRT if it aborted pcb. */
static err_t end_connection(struct tcp_pcb *pcb)
{
    if (pcb == owner) {
        int busy = wb_engine_unacked(&eng) != 0;
        drop_owner();
        if (busy) {
            tcp_abort(pcb);
            return ERR_ABRT;
        }
    }
    tcp_arg(pcb, NULL);
    tcp_recv(pcb, NULL);
    tcp_sent(pcb, NULL);
    tcp_poll(pcb, NULL, 0);
    tcp_err(pcb, NULL);
    if (tcp_close(pcb) != ERR_OK) {
        tcp_abort(pcb);
        return ERR_ABRT;
    }
    return ERR_OK;
}

/* Make pcb the engine's connection. A quiet engine just starts fresh framing
 * for it; a busy one belongs to a connection that is being replaced, which is
 * aborted first (its queued segments reference the ring). */
static void take_ownership(struct tcp_pcb *pcb)
{
    if (owner == pcb)
        return;
    if (owner != NULL && !wb_engine_quiet(&eng)) {
        struct tcp_pcb *old = owner;
        drop_owner();
        tcp_abort(old);                        /* bridge_err: no longer owner */
    }
    drop_owner();
    owner = pcb;
}

static void bridge_err(void *arg, err_t err)
{
    (void)err;
    /* The pcb is already freed; arg is the pointer it had. */
    if (arg != NULL && arg == (void *)owner)
        drop_owner();
}

static err_t bridge_sent(void *arg, struct tcp_pcb *pcb, u16_t len)
{
    (void)arg;
    if (pcb != owner)
        return ERR_OK;
    wb_engine_acked(&eng, len);
    pump(pcb);
    /* Bit 3 (D9): response sent */
    debug_leds_out_write(debug_leds_out_read() | 0x08);
    return ERR_OK;
}

/* Every 0.5 s: retry a write that failed with nothing in flight (so no ACK
 * would come to call bridge_sent). */
static err_t bridge_poll(void *arg, struct tcp_pcb *pcb)
{
    (void)arg;
    if (pcb == owner)
        pump(pcb);
    return ERR_OK;
}

static err_t bridge_recv(void *arg, struct tcp_pcb *pcb, struct pbuf *p, err_t err)
{
    (void)arg;

    if (err != ERR_OK || p == NULL) {
        if (p != NULL)
            pbuf_free(p);
        return end_connection(pcb);
    }

    /* Bit 2 (D8): data received */
    debug_leds_out_write(debug_leds_out_read() | 0x04);

    if (pcb != owner) {
        /* An older connection speaking again while the engine is busy with a
         * newer one: refuse it rather than interleave two streams. */
        if (owner != NULL && !wb_engine_quiet(&eng)) {

            pbuf_free(p);
            tcp_arg(pcb, NULL);
            tcp_err(pcb, NULL);
            tcp_abort(pcb);
            return ERR_ABRT;
        }
        take_ownership(pcb);
    }

    /* Requests may span TCP segments, and one segment may carry several
     * back-to-back requests: queue the bytes and let the engine frame them. */
    if (rx_held == NULL) {
        rx_held = p;
        rx_held_off = 0;
    } else {
        pbuf_cat(rx_held, p);
    }
    pump(pcb);
    return ERR_OK;
}

static err_t bridge_accept(void *arg, struct tcp_pcb *new_pcb, err_t err)
{
    (void)arg;
    if (err != ERR_OK || new_pcb == NULL)
        return ERR_VAL;

    take_ownership(new_pcb);                   /* fresh framing per connection */
    tcp_arg(new_pcb, new_pcb);
    /* No Nagle: the last, partial segment of a response must not wait for
     * the ACK of the one before it, which the host delays (a two-segment
     * reply used to stall ~40 ms). The host already sets TCP_NODELAY. */
    tcp_nagle_disable(new_pcb);
    tcp_recv(new_pcb, bridge_recv);
    tcp_sent(new_pcb, bridge_sent);            /* ACKs free ring space */
    tcp_poll(new_pcb, bridge_poll, 1);
    tcp_err(new_pcb, bridge_err);
    return ERR_OK;
}

/* ---- PHY (MDIO, bit-banged through LiteEth's ethphy_mdio CSRs) ----------- */

/* Microseconds to wait between frames once the previous one has left the
 * TX slot (ethernetif.c): its tail in the MAC's FIFO plus the inter-frame
 * gap, at the link's speed. Unknown speed: assume 10 Mbit/s. */
uint32_t eth_tx_gap_us = 120;

static uint32_t now_ms(void)
{
    timer0_update_value_write(1);
    return (0xFFFFFFFFu - timer0_value_read()) / (CONFIG_CLOCK_FREQUENCY / 1000);
}

#ifdef CSR_ETHPHY_MDIO_W_ADDR
#define MDIO_CLK 0x01
#define MDIO_OE  0x02
#define MDIO_DO  0x04

static void mdio_delay(void)
{
    for (volatile int i = 0; i < 100; i++)
        ;
}

static void mdio_bits(uint32_t word, int n)
{
    word <<= 32 - n;
    for (; n > 0; n--, word <<= 1) {
        uint32_t d = (word & 0x80000000u) ? MDIO_DO : 0;
        ethphy_mdio_w_write(MDIO_OE | d);
        mdio_delay();
        ethphy_mdio_w_write(MDIO_OE | d | MDIO_CLK);
        mdio_delay();
        ethphy_mdio_w_write(MDIO_OE | d);
    }
}

static void mdio_release(void)
{
    for (int i = 0; i < 2; i++) {
        mdio_delay();
        ethphy_mdio_w_write(MDIO_CLK);
        mdio_delay();
        ethphy_mdio_w_write(0);
    }
}

static uint32_t mdio_read(uint32_t addr, uint32_t reg)
{
    uint32_t v = 0;
    mdio_bits(0xFFFFFFFFu, 32);                /* preamble */
    mdio_bits((0x1u << 12) | (0x2u << 10) | (addr << 5) | reg, 14);
    mdio_release();                            /* turnaround */
    for (int i = 0; i < 16; i++) {
        v = (v << 1) | (ethphy_mdio_r_read() & 1);
        ethphy_mdio_w_write(MDIO_CLK);
        mdio_delay();
        ethphy_mdio_w_write(0);
        mdio_delay();
    }
    mdio_release();
    return v;
}

static void mdio_write(uint32_t addr, uint32_t reg, uint32_t value)
{
    mdio_bits(0xFFFFFFFFu, 32);
    mdio_bits((0x1u << 12) | (0x1u << 10) | (addr << 5) | reg, 14);
    mdio_bits((0x2u << 16) | (value & 0xFFFFu), 18);
    mdio_release();
}

#define PHY_MDIO_READ(a, r)     mdio_read((a), (r))
#define PHY_MDIO_WRITE(a, r, v) mdio_write((a), (r), (v))
#define PHY_NOW_MS()            now_ms()
#include "phy.h"
#endif

static void bring_up_phy(void)
{
#ifdef CSR_ETHPHY_MDIO_W_ADDR
    link_state = phy_init();
    if (phy_is_100(link_state))
        eth_tx_gap_us = 15;
#else
    link_state = 1u << 5;                      /* PHY_STATE_NO_PHY */
#endif
}

/* ---- Main ----------------------------------------------------------------- */

int main(void)
{
    /* Bit 0 (D6): main() reached */
    debug_leds_out_write(0x01);

    timer0_en_write(0);
    timer0_reload_write(0xffffffff);
    timer0_load_write(0xffffffff);
    timer0_en_write(1);

    /* No valid identity (unpatched placeholder): never join the network,
     * so an unpatched bitstream cannot claim any board's MAC/IP.
     * 0x0A (D7+D9): halted, no identity. */
    if (!identity_load()) {
        debug_leds_out_write(0x0A);
        while (1) ;
    }

    /* 10/half with auto-negotiation off out of power-up: switch the PHY to
     * auto-negotiation (100/full with the lab switch) before the network
     * comes up. 0x0C (D8+D9) while waiting for the link. */
    debug_leds_out_write(0x0C);
    bring_up_phy();

    lwip_init();

    /* Bit 1 (D7): lwIP initialised */
    debug_leds_out_write(0x03);

    struct netif netif;
    ip4_addr_t ipaddr, netmask, gateway;
    IP4_ADDR(&ipaddr,  board_identity.ip[0], board_identity.ip[1],
                       board_identity.ip[2], board_identity.ip[3]);
    IP4_ADDR(&netmask, 255, 255, 255, 0);
    IP4_ADDR(&gateway, 192, 168,   1,   1);

    netif_add(&netif, &ipaddr, &netmask, &gateway,
              NULL, ethernetif_init, ethernet_input);
    /* 0x04: after netif_add */
    debug_leds_out_write(0x04);

    netif_set_default(&netif);
    netif_set_up(&netif);
    /* 0x05: after netif_set_up (gratuitous ARP may fire here) */
    debug_leds_out_write(0x05);

    struct tcp_pcb *listen_pcb = tcp_new();
    /* 0x06: after tcp_new */
    debug_leds_out_write(0x06);

    tcp_bind(listen_pcb, IP_ADDR_ANY, BRIDGE_PORT);
    /* 0x07: after tcp_bind */
    debug_leds_out_write(0x07);

    listen_pcb = tcp_listen(listen_pcb);
    if (!listen_pcb) {
        /* 0x0F: tcp_listen() returned NULL — halt with all debug LEDs on */
        debug_leds_out_write(0x0F);
        while (1) ;
    }
    /* 0x08: after tcp_listen */
    debug_leds_out_write(0x08);

    tcp_accept(listen_pcb, bridge_accept);

    /* Bits 0+1+3 (D6+D7+D9): init complete, listening */
    debug_leds_out_write(0x0B);

    while (1) {
        ethernetif_input(&netif);
        sys_check_timeouts();
    }

    return 0;
}
