/*
 * ethernetif.c -- lwIP netif driver for the LiteEth MAC DMA.
 *
 * This file is the only piece of code that touches the Ethernet hardware
 * directly.  Everything above (IP, ARP, TCP) is handled by lwIP.
 *
 * Hardware layout (from generated/mem.h and lwipopts.h):
 *
 *   ETHMAC_BASE
 *   +-----------+
 *   | RX slot 0 |  ETHMAC_SLOT_SIZE bytes  (DMA writer: network -> SRAM)
 *   | RX slot 1 |
 *   +-----------+
 *   | TX slot 0 |  ETHMAC_SLOT_SIZE bytes  (DMA reader: SRAM -> network)
 *   | TX slot 1 |
 *   +-----------+
 *
 * The hardware handles preamble and CRC (CSR_ETHMAC_PREAMBLE_CRC_ADDR is
 * defined), so frames in the DMA slots start directly at the destination MAC.
 *
 * TX path:  flatten the lwIP pbuf chain into the next TX slot, set length,
 *           trigger the DMA reader, advance the slot index.
 *
 * RX path:  poll the DMA writer event flag; if set, copy the frame out of
 *           the RX slot into a freshly allocated pbuf, clear the flag, hand
 *           the pbuf to ethernet_input().
 */

#include <string.h>

#include <generated/csr.h>
#include <generated/mem.h>
#include <system.h>

/* Event bit for both the RX writer and TX reader interrupt pending registers. */
#define ETHMAC_EV_SRAM_WRITER  0x1
#define ETHMAC_EV_SRAM_READER  0x1

#include "lwip/opt.h"
#include "lwip/pbuf.h"
#include "lwip/netif.h"
#include "lwip/etharp.h"
#include "netif/ethernet.h"

/* ---- MAC address ------------------------------------------------------- */

/*
 * Per-board MAC, read from the identity ROM at boot (see identity.h); the
 * lab host patches it into the bitstream at flash time.
 */
#include "identity.h"

/* Pace transmitted frames in software (see low_level_output). */
#ifndef ETH_TX_PACING
#define ETH_TX_PACING 1
#endif

/* ---- TX state ---------------------------------------------------------- */

static uint32_t txslot = 0;
static int tx_busy;   /* a frame was started and may still be in the MAC */
extern uint32_t eth_tx_gap_us;   /* wishbone_tcp.c, from the link speed */

static inline uint8_t *tx_buf(void)
{
    return (uint8_t *)(ETHMAC_BASE + ETHMAC_SLOT_SIZE * (ETHMAC_RX_SLOTS + txslot));
}

/* ---- Receive queue -----------------------------------------------------
 *
 * The MAC has only two RX slots, and a frame that arrives while both are
 * full is dropped. The CPU can be busy for a while without returning to the
 * main loop: generating a long reply, or waiting for each transmitted frame
 * to leave (see low_level_output). So those loops call ethernetif_rx_stash(),
 * which copies waiting frames into pool pbufs (at most PBUF_POOL_SIZE) and
 * frees the slots; ethernetif_input() hands the stashed frames to lwIP first.
 */
static struct pbuf *low_level_input(struct netif *netif);
static struct pbuf *rxq[PBUF_POOL_SIZE];
static uint32_t rxq_head, rxq_count;

void ethernetif_rx_stash(void)
{
    while (rxq_count < PBUF_POOL_SIZE &&
           (ethmac_sram_writer_ev_pending_read() & ETHMAC_EV_SRAM_WRITER)) {
        struct pbuf *p = low_level_input(NULL);
        if (p == NULL)
            break;
        rxq[(rxq_head + rxq_count) % PBUF_POOL_SIZE] = p;
        rxq_count++;
    }
}

/*
 * Copy a pbuf chain into a TX slot with 32-bit stores. Every store to the
 * slot is an uncached bus write, so storing bytes (memcpy at -Os) cost four
 * bus writes per word. The chain's pieces start at any byte offset (the
 * payload pbufs point into the bridge's ring), so bytes are merged into
 * whole little-endian words: aligned source words are shifted into place,
 * odd leading/trailing bytes go one at a time. Returns the frame length.
 */
static uint32_t copy_to_slot(volatile uint32_t *dst, const struct pbuf *p)
{
    uint32_t acc = 0, nacc = 0, len = 0;    /* nacc: bytes held in acc */
    for (const struct pbuf *q = p; q != NULL; q = q->next) {
        const uint8_t *src = (const uint8_t *)q->payload;
        uint32_t n = q->len;
        len += n;
        while (n && ((uintptr_t)src & 3)) {
            acc |= (uint32_t)*src++ << (8 * nacc);
            n--;
            if (++nacc == 4) { *dst++ = acc; acc = 0; nacc = 0; }
        }
        const uint32_t *w = (const uint32_t *)src;
        uint32_t words = n / 4;
        if (nacc == 0) {
            for (uint32_t i = 0; i < words; i++)
                *dst++ = w[i];
        } else {
            uint32_t lo = 8 * nacc, hi = 32 - lo;
            for (uint32_t i = 0; i < words; i++) {
                uint32_t v = w[i];
                *dst++ = acc | (v << lo);
                acc = v >> hi;
            }
        }
        src += 4 * words;
        n -= 4 * words;
        while (n--) {
            acc |= (uint32_t)*src++ << (8 * nacc);
            if (++nacc == 4) { *dst++ = acc; acc = 0; nacc = 0; }
        }
    }
    if (nacc)
        *dst = acc;
    return len;
}

/* ---- Transmit ---------------------------------------------------------- */

/*
 * low_level_output -- called by lwIP when it wants to send an Ethernet frame.
 *
 * p is a pbuf chain.  We flatten the entire chain into one DMA slot and
 * trigger transmission.  The chain total length must not exceed ETHMAC_SLOT_SIZE.
 */
static err_t low_level_output(struct netif *netif, struct pbuf *p)
{
    (void)netif;

    /* 0x0E: entered low_level_output, waiting for TX ready */
    debug_leds_out_write(0x0E);

    /* Copy the frame into the free TX slot first, while the previous frame
     * (in the other slot) is still on the wire, so the copy costs no wire
     * time. This slot held the frame before the previous one, and that one
     * finished before the previous one started (the pacing below waits for
     * it), so nothing is reading it. */
    if (p->tot_len > ETHMAC_SLOT_SIZE)
        return ERR_BUF;       /* frame too large -- should not happen */
    uint32_t len = copy_to_slot((volatile uint32_t *)tx_buf(), p);
    /* No cache flush: the MAC's slots are in the uncached I/O region
     * (0xB0000000), so the stores above went straight to its SRAM. */

    /* Wait until the DMA reader is free. */
    while (!ethmac_sram_reader_ready_read())
        ;
#if ETH_TX_PACING
    /* One frame on the wire at a time. Waiting for the reader's command
     * queue alone is not enough: the frame it took may still be streaming
     * (~120 us for a full one at 100 Mbit), and the next would follow it
     * with too short an inter-frame gap (LiteEth's RMII gap counts too few
     * cycles), or, with both TX slots busy, the slot being sent could be
     * overwritten. Frames that went out back to back were lost on the
     * boards, and each loss cost a ~1.5 s TCP retransmission timeout. So
     * wait for the previous frame's "done" event (the reader has handed the
     * whole slot to the MAC), then for the MAC's FIFO (<= 128 bytes) and the
     * gap to drain: eth_tx_gap_us, 15 us at 100 Mbit/s, 120 us at 10. */
    if (tx_busy) {
        while (!(ethmac_sram_reader_ev_pending_read() & ETHMAC_EV_SRAM_READER))
            ethernetif_rx_stash();
        timer0_update_value_write(1);
        uint32_t t0 = timer0_value_read();
        for (;;) {
            ethernetif_rx_stash();
            timer0_update_value_write(1);
            if (t0 - timer0_value_read() >= CONFIG_CLOCK_FREQUENCY / 1000000 * eth_tx_gap_us)
                break;
        }
    }
    ethmac_sram_reader_ev_pending_write(ETHMAC_EV_SRAM_READER);
#endif

    /* 0x0F: TX ready, about to send */
    debug_leds_out_write(0x0F);

    ethmac_sram_reader_slot_write(txslot);
    ethmac_sram_reader_length_write(len);
    ethmac_sram_reader_start_write(1);
    tx_busy = 1;

    txslot = (txslot + 1) % ETHMAC_TX_SLOTS;

    /* 0x0B: TX triggered successfully */
    debug_leds_out_write(0x0B);

    return ERR_OK;
}

/* ---- Receive ----------------------------------------------------------- */

/*
 * low_level_input -- poll the DMA writer for a received frame.
 *
 * Returns a pbuf containing the frame, or NULL if nothing arrived.
 * The caller owns the pbuf and must call pbuf_free() when done.
 */
static struct pbuf *low_level_input(struct netif *netif)
{
    (void)netif;

    if (!(ethmac_sram_writer_ev_pending_read() & ETHMAC_EV_SRAM_WRITER))
        return NULL;

    uint32_t rxslot = ethmac_sram_writer_slot_read();
    uint32_t rxlen  = ethmac_sram_writer_length_read();

    uint8_t *src = (uint8_t *)(ETHMAC_BASE + ETHMAC_SLOT_SIZE * rxslot);

    /* No cache flush: the RX slots are in the uncached I/O region. */
    struct pbuf *p = pbuf_alloc(PBUF_RAW, rxlen, PBUF_POOL);
    if (p != NULL && p->next == NULL && ((uintptr_t)p->payload & 3) == 0) {
        /* One pool pbuf holds a whole frame: copy it in words (each read of
         * the slot is an uncached bus read). */
        const volatile uint32_t *s32 = (const volatile uint32_t *)src;
        uint32_t *d32 = (uint32_t *)p->payload;
        for (uint32_t i = 0; i < (rxlen + 3) / 4; i++)
            d32[i] = s32[i];
    } else if (p != NULL) {
        uint32_t copied = 0;
        for (struct pbuf *q = p; q != NULL; q = q->next) {
            uint32_t chunk = (copied + q->len <= rxlen) ? q->len : rxlen - copied;
            memcpy(q->payload, src + copied, chunk);
            copied += chunk;
        }
    }

    /* Clear the event flag -- this frees the RX slot for the next frame. */
    ethmac_sram_writer_ev_pending_write(ETHMAC_EV_SRAM_WRITER);

    return p;
}

/*
 * ethernetif_input -- call this from the main loop every iteration.
 *
 * Polls for a received frame and, if one arrived, passes it up to lwIP's
 * ethernet_input() which dispatches to ARP, IP, and then TCP.
 */
void ethernetif_input(struct netif *netif)
{
    struct pbuf *p;
    if (rxq_count) {
        p = rxq[rxq_head];
        rxq_head = (rxq_head + 1) % PBUF_POOL_SIZE;
        rxq_count--;
    } else {
        p = low_level_input(netif);
    }
    if (p == NULL)
        return;

    if (netif->input(p, netif) != ERR_OK)
        pbuf_free(p);
}

/* ---- Initialisation ---------------------------------------------------- */

/*
 * ethernetif_init -- passed to netif_add() as the init callback.
 *
 * Fills in the netif fields that lwIP needs: the MAC address, interface
 * flags, and the two function pointers for ARP output and raw frame output.
 */
err_t ethernetif_init(struct netif *netif)
{
    netif->hwaddr_len = ETH_HWADDR_LEN;
    for (int i = 0; i < ETH_HWADDR_LEN; i++)
        netif->hwaddr[i] = board_identity.mac[i];

    netif->mtu   = 1500;
    netif->flags = NETIF_FLAG_BROADCAST | NETIF_FLAG_ETHARP | NETIF_FLAG_LINK_UP;

    netif->output     = etharp_output;   /* lwIP ARP -> IP output */
    netif->linkoutput = low_level_output; /* raw frame -> hardware */

    /* Clear the event flags so we start from a clean state. */
    ethmac_sram_writer_ev_pending_write(ETHMAC_EV_SRAM_WRITER);
    ethmac_sram_reader_ev_pending_write(ETHMAC_EV_SRAM_READER);

    txslot = 0;
    tx_busy = 0;

    return ERR_OK;
}
