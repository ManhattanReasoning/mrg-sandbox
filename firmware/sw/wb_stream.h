/*
 * wb_stream.h -- streamed (multi-segment) Wishbone read responses.
 *
 * Three request kinds whose response can be far larger than the 2 KB user
 * region. The body is generated on the fly, a few words at a time, into the
 * bridge's transmit ring (wb_engine.h), so the SRAM never holds more than the
 * ring of it:
 *
 *   OP_READ | OP_FLAG_FIXED_ADDR (0x82), "FIFO read":
 *     header: 0x82, length = 1, address = one register (byte offset)
 *     data:   [count]
 *     Reads the same register `count` times (a FIFO pop port, or a design
 *     that auto-increments its own read pointer), 1 <= count <= WB_STREAM_MAX_WORDS.
 *
 *   OP_SWEEP (0x03), "paged window sweep":
 *     header: 0x03, length = 4, address = window start (byte offset)
 *     data:   [page_reg, first_page, n_pages, words_per_page]
 *     For page = first_page .. first_page + n_pages - 1:
 *         write `page` to the register at byte offset page_reg,
 *         then read words_per_page words from the window.
 *     One request per frame for designs (like a paged framebuffer) that
 *     expose a page register plus a window.
 *
 *   OP_SWEEP_DIRTY (0x04), "changed pages only":
 *     header: 0x04, length = 4, address = window start (byte offset)
 *     data:   [page_reg, dirty_base, n_pages, words_per_page]
 *     The design exposes a dirty bitmap of ceil(n_pages / 32) words at byte
 *     offset dirty_base (bit j of word k = page 32k + j changed), cleared by
 *     the read (the design sets a bit again for any write after it). The
 *     firmware reads the bitmap once, then for each dirty page, in order,
 *     sends the page index as one word followed by the page's words.
 *     n_pages <= WB_DIRTY_MAX_PAGES. No dirty page: a 0-word reply.
 *
 * Response: exactly the existing format -- status 0x00, 24-bit word count,
 * then the words big-endian -- so the host agent's recv_response(), which
 * reads `count` words after the header, relays it unchanged. Errors are the
 * usual 4-byte status 0x01 reply.
 *
 * Firmware older than these ops treats 0x82 as a plain incrementing read (it
 * ignored the flag on reads) and answers 0x03/0x04 with an error, so a client
 * must check OP_INFO (wb_engine.h) before sending any of them.
 *
 * Header-only so the same code runs in the firmware and in a native unit
 * test: the includer defines WB_READ(word_index) and WB_WRITE(word_index,
 * value) before including this file.
 */
#ifndef WB_STREAM_H
#define WB_STREAM_H

#include <stdint.h>

#if !defined(WB_READ) || !defined(WB_WRITE)
#error "define WB_READ(word) and WB_WRITE(word, value) before including wb_stream.h"
#endif

#ifndef WB_REGION_WORDS
#define WB_REGION_WORDS 512u
#endif

#define WB_OP_READ_FIFO   0x82u   /* OP_READ | OP_FLAG_FIXED_ADDR */
#define WB_OP_SWEEP       0x03u
#define WB_OP_SWEEP_DIRTY 0x04u
#ifndef WB_DIRTY_MAX_PAGES
#define WB_DIRTY_MAX_PAGES 512u     /* 16 bitmap words held in the state */
#endif
/* The response length field is 24 bits of words. */
#define WB_STREAM_MAX_WORDS 0xFFFFFFu

enum { WB_STREAM_NONE = 0, WB_STREAM_FIFO = 1, WB_STREAM_SWEEP = 2,
       WB_STREAM_DIRTY = 3 };

struct wb_stream {
    uint8_t  kind;        /* WB_STREAM_* ; NONE when idle */
    uint32_t addr;        /* word index: FIFO register or window start */
    uint32_t page_reg;    /* word index of the page register (sweep) */
    uint32_t page;        /* current page (sweep) */
    uint32_t wpp;         /* words per page (sweep) */
    uint32_t in_page;     /* words of the current page already read */
    uint32_t remaining;   /* words still to generate */
    uint32_t dirty[WB_DIRTY_MAX_PAGES / 32];  /* dirty sweep: pages left */
};

static inline uint32_t wb_stream_popcount(uint32_t v)
{
    uint32_t n = 0;
    while (v) { v &= v - 1; n++; }
    return n;
}

/* Arm a dirty-pages sweep. All arguments are word indices / counts, already range-checked by the
 * caller. Reads (and so clears) the design's dirty bitmap. Returns the
 * response word count, possibly 0. */
static inline uint32_t wb_stream_arm_dirty(struct wb_stream *s, uint32_t window,
                                           uint32_t page_reg, uint32_t dirty_base,
                                           uint32_t n_pages, uint32_t wpp)
{
    uint32_t pages = 0, words = (n_pages + 31) / 32;
    for (uint32_t k = 0; k < WB_DIRTY_MAX_PAGES / 32; k++) {
        uint32_t v = 0;
        if (k < words) {
            v = WB_READ(dirty_base + k);
            if (k == words - 1 && (n_pages & 31))
                v &= (1u << (n_pages & 31)) - 1;
        }
        s->dirty[k] = v;
        pages += wb_stream_popcount(v);
    }
    s->addr = window;
    s->page_reg = page_reg;
    s->page = 0;
    s->wpp = wpp;
    s->in_page = 0;
    s->remaining = pages * (wpp + 1);
    s->kind = s->remaining ? WB_STREAM_DIRTY : WB_STREAM_NONE;
    return s->remaining;
}

/* Check a dirty sweep's parameters (byte offsets in, as on the wire). */
static inline int wb_stream_dirty_ok(uint32_t window, uint32_t page_reg,
                                     uint32_t dirty_base, uint32_t n_pages,
                                     uint32_t wpp)
{
    if ((window | page_reg | dirty_base) & 3)
        return 0;
    window /= 4; page_reg /= 4; dirty_base /= 4;
    return page_reg < WB_REGION_WORDS && wpp >= 1 && wpp <= WB_REGION_WORDS &&
           window + wpp <= WB_REGION_WORDS && n_pages >= 1 &&
           n_pages <= WB_DIRTY_MAX_PAGES &&
           dirty_base + (n_pages + 31) / 32 <= WB_REGION_WORDS &&
           n_pages <= WB_STREAM_MAX_WORDS / (wpp + 1);
}

static inline uint32_t wb_stream_be32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8) | (uint32_t)p[3];
}

/* Total request size (header + data) for a stream opcode, or 0 if `op` is
 * not one of them. */
static inline uint32_t wb_stream_request_len(uint8_t op)
{
    if (op == WB_OP_READ_FIFO)
        return 8 + 4;
    if (op == WB_OP_SWEEP || op == WB_OP_SWEEP_DIRTY)
        return 8 + 16;
    return 0;
}

/*
 * Validate a complete stream request and arm `s`. Returns the response word
 * count (>= 0; only a dirty sweep can be 0), or -1 if the request is
 * malformed or out of range (the caller sends the normal error reply; `s`
 * stays idle).
 */
static inline int32_t wb_stream_start(struct wb_stream *s,
                                       const uint8_t *req, uint32_t req_len)
{
    uint8_t op = req[0];

    s->kind = WB_STREAM_NONE;
    if (req_len == 0 || req_len != wb_stream_request_len(op))
        return -1;
    uint32_t length = ((uint32_t)req[1] << 16) | ((uint32_t)req[2] << 8) | req[3];
    uint32_t addr   = wb_stream_be32(req + 4);
    if (addr & 3)
        return -1;
    uint32_t word = addr / 4;

    if (op == WB_OP_READ_FIFO) {
        uint32_t count = wb_stream_be32(req + 8);
        if (length != 1 || word >= WB_REGION_WORDS ||
            count == 0 || count > WB_STREAM_MAX_WORDS)
            return -1;
        s->kind = WB_STREAM_FIFO;
        s->addr = word;
        s->remaining = count;
        return (int32_t)count;
    }

    if (op == WB_OP_SWEEP_DIRTY) {
        uint32_t page_reg = wb_stream_be32(req + 8);
        uint32_t dirty    = wb_stream_be32(req + 12);
        uint32_t n_pages  = wb_stream_be32(req + 16);
        uint32_t wpp      = wb_stream_be32(req + 20);
        if (length != 4 || !wb_stream_dirty_ok(addr, page_reg, dirty, n_pages, wpp))
            return -1;
        return (int32_t)wb_stream_arm_dirty(s, word, page_reg / 4, dirty / 4,
                                       n_pages, wpp);
    }

    /* WB_OP_SWEEP */
    uint32_t page_reg = wb_stream_be32(req + 8);
    uint32_t first    = wb_stream_be32(req + 12);
    uint32_t n_pages  = wb_stream_be32(req + 16);
    uint32_t wpp      = wb_stream_be32(req + 20);
    if (length != 4 || (page_reg & 3) || page_reg / 4 >= WB_REGION_WORDS)
        return -1;
    if (wpp == 0 || n_pages == 0 || wpp > WB_REGION_WORDS ||
        word + wpp > WB_REGION_WORDS)
        return -1;
    if (n_pages > WB_STREAM_MAX_WORDS / wpp)
        return -1;
    s->kind = WB_STREAM_SWEEP;
    s->addr = word;
    s->page_reg = page_reg / 4;
    s->page = first;
    s->wpp = wpp;
    s->in_page = 0;
    s->remaining = n_pages * wpp;
    return (int32_t)s->remaining;
}

/*
 * Generate up to `max_bytes` (rounded down to whole words) of the response
 * body into `dst`, big-endian. Returns the bytes written; when `remaining`
 * reaches 0 the stream goes idle. Bus side effects (FIFO pops, page writes)
 * happen exactly once per word / page, in order, however the body is split.
 */
static inline uint32_t wb_stream_fill(struct wb_stream *s, uint8_t *dst,
                                      uint32_t max_bytes)
{
    uint32_t n = max_bytes / 4;
    if (n > s->remaining)
        n = s->remaining;
    uint8_t *p = dst;
    uint32_t left = n;

    if (s->kind == WB_STREAM_FIFO) {
        uint32_t a = s->addr;
        while (left--) {
            uint32_t v = WB_READ(a);
            p[0] = (uint8_t)(v >> 24); p[1] = (uint8_t)(v >> 16);
            p[2] = (uint8_t)(v >> 8);  p[3] = (uint8_t)v;
            p += 4;
        }
    } else if (s->kind == WB_STREAM_SWEEP) {
        while (left) {
            if (s->in_page == 0)
                WB_WRITE(s->page_reg, s->page);
            uint32_t run = s->wpp - s->in_page;
            if (run > left)
                run = left;
            uint32_t a = s->addr + s->in_page;
            for (uint32_t i = 0; i < run; i++) {
                uint32_t v = WB_READ(a + i);
                p[0] = (uint8_t)(v >> 24); p[1] = (uint8_t)(v >> 16);
                p[2] = (uint8_t)(v >> 8);  p[3] = (uint8_t)v;
                p += 4;
            }
            left -= run;
            s->in_page += run;
            if (s->in_page == s->wpp) {
                s->in_page = 0;
                s->page++;
            }
        }
    } else if (s->kind == WB_STREAM_DIRTY) {
        /* Records of wpp + 1 words: page index, then the page. in_page 0 is
         * the index word; s->page is the page being sent. */
        while (left) {
            if (s->in_page == 0) {
                uint32_t k = s->page / 32;
                while (k < WB_DIRTY_MAX_PAGES / 32 && s->dirty[k] == 0)
                    k++;
                if (k == WB_DIRTY_MAX_PAGES / 32)
                    break;                         /* cannot happen: remaining > 0 */
                uint32_t bits = s->dirty[k], j = 0;
                while (!(bits & (1u << j)))
                    j++;
                s->dirty[k] &= ~(1u << j);
                s->page = 32 * k + j;
                WB_WRITE(s->page_reg, s->page);
                p[0] = (uint8_t)(s->page >> 24); p[1] = (uint8_t)(s->page >> 16);
                p[2] = (uint8_t)(s->page >> 8);  p[3] = (uint8_t)s->page;
                p += 4;
                left--;
                s->in_page = 1;
                continue;
            }
            uint32_t run = s->wpp + 1 - s->in_page;
            if (run > left)
                run = left;
            uint32_t a = s->addr + s->in_page - 1;
            for (uint32_t i = 0; i < run; i++) {
                uint32_t v = WB_READ(a + i);
                p[0] = (uint8_t)(v >> 24); p[1] = (uint8_t)(v >> 16);
                p[2] = (uint8_t)(v >> 8);  p[3] = (uint8_t)v;
                p += 4;
            }
            left -= run;
            s->in_page += run;
            if (s->in_page == s->wpp + 1)
                s->in_page = 0;
        }
    } else {
        return 0;
    }

    s->remaining -= n;
    if (s->remaining == 0)
        s->kind = WB_STREAM_NONE;
    return n * 4;
}

#endif /* WB_STREAM_H */
