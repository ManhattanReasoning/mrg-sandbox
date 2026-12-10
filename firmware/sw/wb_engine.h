/*
 * wb_engine.h -- the bridge's request/response engine, without lwIP.
 *
 * Holds the request being framed, executes complete requests against the
 * user region, and writes every response into one transmit ring. The network
 * side (wishbone_tcp.c) hands ring bytes to lwIP *without copying them*
 * (tcp_write with no TCP_WRITE_FLAG_COPY) and reports what the peer has
 * acknowledged, which is what frees ring space.
 *
 * Why zero-copy: a copied tcp_write takes a pbuf of the segment's size from
 * lwIP's 3 KB heap, so at most one full segment fit at a time, and a long
 * streamed reply (wb_stream.h) waited on the peer's delayed ACK, or on a
 * retransmission timeout, after almost every segment. Here the heap holds
 * only the ~70-byte header pbufs, and the ring bounds how much is in flight.
 *
 * Ring rules:
 *   acked <= queued <= head <= acked + WB_RING_LEN   (free-running counters)
 *   [acked, queued): handed to lwIP, not yet acknowledged -- lwIP may still
 *                    retransmit it, so it must not change.
 *   [queued, head):  generated, not yet handed to lwIP.
 * A request runs only once its whole response (for a stream: its 4-byte
 * header) fits in the free space, so a read with side effects (a FIFO pop,
 * a clear-on-read register) happens exactly once and its data is never
 * dropped. Streamed words are generated as space frees up.
 *
 * Header-only, like wb_stream.h, so it is unit-tested natively. Define
 * WB_READ, WB_WRITE and WB_REGION_WORDS, then include wb_stream.h and this.
 */
#ifndef WB_ENGINE_H
#define WB_ENGINE_H

#include <stdint.h>
#include <string.h>

#ifndef WB_STREAM_H
#error "include wb_stream.h before wb_engine.h"
#endif

/* ---- Protocol ------------------------------------------------------------
 *
 * Request (big-endian): opcode, 24-bit length, 32-bit byte address, data.
 * Response: status, 24-bit word count, words. See wishbone_tcp.c.
 */
#define WB_OP_WRITE           0x01u
#define WB_OP_READ            0x02u
#define WB_OP_FLAG_FIXED_ADDR 0x80u
/* Capability probe: length 0, address 0, no data. Firmware without it
 * answers every opcode it doesn't know with the 4-byte error reply, so the
 * probe is safe to send to any firmware. */
#define WB_OP_INFO            0x05u

#define WB_STATUS_OK    0x00u
#define WB_STATUS_ERROR 0x01u

/* OP_INFO reply, WB_INFO_WORDS words:
 *   [0] WB_INFO_MAGIC ("MRGF")
 *   [1] protocol version (2: the ops below; 1 was write/read only)
 *   [2] capability bits, WB_CAP_*
 *   [3] (WB_DIRTY_MAX_PAGES << 16) | WB_REGION_WORDS
 *   [4] Ethernet link state (phy.h, PHY_STATE_*: speed, link, PHY address);
 *       clients must accept 4 or more words. */
#define WB_INFO_MAGIC      0x4D524746u
#define WB_PROTOCOL_VERSION 2u
#define WB_CAP_READ_FIFO   (1u << 0)
#define WB_CAP_SWEEP       (1u << 1)
#define WB_CAP_SWEEP_DIRTY (1u << 2)
#define WB_INFO_WORDS      5u
/* The link state word; the includer may point it at the PHY state. */
#ifndef WB_LINK_STATE
#define WB_LINK_STATE 0u
#endif

#define WB_HEADER_LEN  8u
/* Largest legal request: a write of every word in the region. */
#define WB_REQ_BUF_LEN (WB_HEADER_LEN + WB_REGION_WORDS * 4u)
/* Largest plain response: a read of every word in the region. */
#define WB_MAX_PLAIN_RESP (4u + WB_REGION_WORDS * 4u)

#ifndef WB_RING_LEN
#define WB_RING_LEN 4096u
#endif
#if (WB_RING_LEN & (WB_RING_LEN - 1)) != 0
#error "WB_RING_LEN must be a power of two"
#endif
#if WB_RING_LEN < WB_MAX_PLAIN_RESP
#error "WB_RING_LEN must hold the largest plain response"
#endif

struct wb_engine {
    uint8_t  req[WB_REQ_BUF_LEN];
    uint32_t req_fill;        /* bytes of request data held in req */
    uint32_t discard;         /* bytes still to drop of a refused request */
    uint8_t  ring[WB_RING_LEN];
    uint32_t head;            /* bytes generated into the ring */
    uint32_t queued;          /* bytes handed to the network */
    uint32_t acked;           /* bytes the peer acknowledged */
    struct wb_stream stream;  /* the streamed body being generated, if any */
};

static inline void wb_engine_reset(struct wb_engine *e)
{
    e->req_fill = 0;
    e->discard = 0;
    e->head = e->queued = e->acked = 0;
    e->stream.kind = WB_STREAM_NONE;
}

/* Nothing pending at all: no request bytes, nothing being generated, and the
 * peer has every byte sent. Only then may the ring be reset or reused by
 * another connection. */
static inline int wb_engine_quiet(const struct wb_engine *e)
{
    return e->req_fill == 0 && e->discard == 0 &&
           e->stream.kind == WB_STREAM_NONE && e->acked == e->head;
}

/* Bytes handed to the network and not yet acknowledged. */
static inline uint32_t wb_engine_unacked(const struct wb_engine *e)
{
    return e->queued - e->acked;
}

static inline uint32_t wb_engine_room(const struct wb_engine *e)
{
    return WB_RING_LEN - (e->head - e->acked);
}

/* head is always word aligned (every response is whole words), and the ring
 * length is a multiple of 4, so a word never straddles the wrap. */
static inline void wb_engine_put32(struct wb_engine *e, uint32_t v)
{
    uint8_t *p = e->ring + (e->head & (WB_RING_LEN - 1));
    p[0] = (uint8_t)(v >> 24);
    p[1] = (uint8_t)(v >> 16);
    p[2] = (uint8_t)(v >> 8);
    p[3] = (uint8_t)v;
    e->head += 4;
}

static inline void wb_engine_put_header(struct wb_engine *e, uint32_t status,
                                        uint32_t words)
{
    wb_engine_put32(e, (status << 24) | (words & 0xFFFFFFu));
}

/* Take request bytes from the network. Returns how many were taken (fewer
 * than len when the request buffer is full; offer the rest again later). */
static inline uint32_t wb_engine_accept(struct wb_engine *e, const uint8_t *data,
                                        uint32_t len)
{
    uint32_t taken = 0;
    if (e->discard) {
        uint32_t d = len < e->discard ? len : e->discard;
        e->discard -= d;
        taken = d;
    }
    uint32_t space = WB_REQ_BUF_LEN - e->req_fill;
    uint32_t n = len - taken;
    if (n > space)
        n = space;
    memcpy(e->req + e->req_fill, data + taken, n);
    e->req_fill += n;
    return taken + n;
}

/* Total size of the request at the front of req, or 0 if its header is not
 * complete yet. May exceed WB_REQ_BUF_LEN (a write that is too long). */
static inline uint32_t wb_engine_request_len(const struct wb_engine *e)
{
    if (e->req_fill < WB_HEADER_LEN)
        return 0;
    uint8_t op = e->req[0];
    uint32_t length = ((uint32_t)e->req[1] << 16) | ((uint32_t)e->req[2] << 8) |
                      e->req[3];
    uint32_t stream_len = wb_stream_request_len(op);
    if (stream_len)
        return stream_len;
    if (op == WB_OP_READ)
        return WB_HEADER_LEN + 4;             /* one data word: the count */
    return WB_HEADER_LEN + length * 4;        /* write payload (or INFO args) */
}

/* Ring space the request's response needs before the request may run. */
static inline uint32_t wb_engine_response_room(const uint8_t *req, uint32_t len)
{
    if (wb_stream_request_len(req[0]))
        return 4;                             /* the header; words follow */
    if (req[0] == WB_OP_READ && len == WB_HEADER_LEN + 4) {
        uint32_t count = wb_stream_be32(req + WB_HEADER_LEN);
        if (count <= WB_REGION_WORDS)
            return 4 + count * 4;
    }
    return 4 + 4 * WB_INFO_WORDS;             /* error, write ack, info */
}

/* Run one complete plain (non-streamed) request; the caller made room. */
static inline void wb_engine_plain(struct wb_engine *e, const uint8_t *req,
                                   uint32_t req_len)
{
    uint8_t  raw_op = req[0];
    uint8_t  op     = raw_op & (uint8_t)~WB_OP_FLAG_FIXED_ADDR;
    uint8_t  fixed  = raw_op & WB_OP_FLAG_FIXED_ADDR;
    uint32_t length = ((uint32_t)req[1] << 16) | ((uint32_t)req[2] << 8) | req[3];
    uint32_t addr   = wb_stream_be32(req + 4);

    if (raw_op == WB_OP_INFO) {
        if (length != 0 || addr != 0 || req_len != WB_HEADER_LEN)
            goto error;
        wb_engine_put_header(e, WB_STATUS_OK, WB_INFO_WORDS);
        wb_engine_put32(e, WB_INFO_MAGIC);
        wb_engine_put32(e, WB_PROTOCOL_VERSION);
        wb_engine_put32(e, WB_CAP_READ_FIFO | WB_CAP_SWEEP | WB_CAP_SWEEP_DIRTY);
        wb_engine_put32(e, ((uint32_t)WB_DIRTY_MAX_PAGES << 16) | WB_REGION_WORDS);
        wb_engine_put32(e, WB_LINK_STATE);
        return;
    }

    /* Addresses must be word-aligned byte offsets inside the user region. */
    if (addr & 3)
        goto error;
    uint32_t word = addr / 4;

    if (op == WB_OP_WRITE) {
        if (req_len != WB_HEADER_LEN + length * 4 || length == 0)
            goto error;
        /* A fixed-address burst only ever touches `word` itself; a normal
         * burst touches [word, word + length). */
        if (fixed ? word >= WB_REGION_WORDS : word + length > WB_REGION_WORDS)
            goto error;
        for (uint32_t i = 0; i < length; i++)
            WB_WRITE(fixed ? word : word + i,
                     wb_stream_be32(req + WB_HEADER_LEN + i * 4));
        wb_engine_put_header(e, WB_STATUS_OK, 0);
        return;
    }

    if (raw_op == WB_OP_READ) {
        if (req_len != WB_HEADER_LEN + 4 || length != 1)
            goto error;
        uint32_t count = wb_stream_be32(req + WB_HEADER_LEN);
        if (count == 0 || count > WB_REGION_WORDS || word + count > WB_REGION_WORDS)
            goto error;
        wb_engine_put_header(e, WB_STATUS_OK, count);
        for (uint32_t i = 0; i < count; i++)
            wb_engine_put32(e, WB_READ(word + i));
        return;
    }

error:
    wb_engine_put_header(e, WB_STATUS_ERROR, 0);
}

/*
 * Make all the progress possible without the network: generate streamed
 * words into free ring space, and run complete requests, in order, whose
 * responses fit. Returns nonzero if anything changed.
 */
static inline int wb_engine_run(struct wb_engine *e)
{
    int progress = 0;
    for (;;) {
        if (e->stream.kind != WB_STREAM_NONE) {
            uint32_t room = wb_engine_room(e);
            uint32_t off = e->head & (WB_RING_LEN - 1);
            uint32_t contig = WB_RING_LEN - off;
            if (contig > room)
                contig = room;
            if (contig < 4)
                return progress;
            e->head += wb_stream_fill(&e->stream, e->ring + off, contig);
            progress = 1;
            continue;
        }

        uint32_t want = wb_engine_request_len(e);
        if (want == 0)
            return progress;
        if (want > WB_REQ_BUF_LEN) {
            /* A write longer than the region: refuse it and drop its
             * payload as it arrives, so framing stays in sync. */
            if (wb_engine_room(e) < 4)
                return progress;
            wb_engine_put_header(e, WB_STATUS_ERROR, 0);
            e->discard = want - e->req_fill;
            e->req_fill = 0;
            progress = 1;
            continue;
        }
        if (e->req_fill < want)
            return progress;
        if (wb_engine_room(e) < wb_engine_response_room(e->req, want))
            return progress;

        if (wb_stream_request_len(e->req[0])) {
            int32_t words = wb_stream_start(&e->stream, e->req, want);
            if (words >= 0)
                wb_engine_put_header(e, WB_STATUS_OK, (uint32_t)words);
            else
                wb_engine_put_header(e, WB_STATUS_ERROR, 0);
        } else {
            wb_engine_plain(e, e->req, want);
        }

        /* Move any bytes of the next request to the front. */
        e->req_fill -= want;
        if (e->req_fill)
            memmove(e->req, e->req + want, e->req_fill);
        progress = 1;
    }
}

/* The generated bytes not yet handed to the network that are contiguous in
 * the ring: sets *p and returns their count (0 if none). */
static inline uint32_t wb_engine_unsent(const struct wb_engine *e, const uint8_t **p)
{
    uint32_t n = e->head - e->queued;
    uint32_t off = e->queued & (WB_RING_LEN - 1);
    if (n > WB_RING_LEN - off)
        n = WB_RING_LEN - off;
    *p = e->ring + off;
    return n;
}

static inline void wb_engine_sent(struct wb_engine *e, uint32_t n)
{
    e->queued += n;
}

static inline void wb_engine_acked(struct wb_engine *e, uint32_t n)
{
    uint32_t unacked = e->queued - e->acked;
    e->acked += n < unacked ? n : unacked;
}

#endif /* WB_ENGINE_H */
