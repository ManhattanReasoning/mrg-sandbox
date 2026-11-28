/*
 * identity.h -- per-board network identity, read from the identity ROM.
 *
 * The SoC has a 512 x 32-bit read-only memory at IDENTITY_BASE (one DP16KD).
 * Every bitstream is built with the same random placeholder in it; the lab
 * host replaces the placeholder with the board's identity at flash time
 * (ecpunpack -> ecpbram -f placeholder -t identity -> ecppack).
 *
 * Identity image (32-bit words, word index = offset / 4):
 *   [0] magic    0x4D524749 ("MRGI")
 *   [1] version  1
 *   [2] board id
 *   [3] IPv4     big-endian, e.g. 0xC0A80165 = 192.168.1.101
 *   [4] MAC hi   0x0000HHHH: MAC bytes 0..1
 *   [5] MAC lo   MAC bytes 2..5, big-endian
 *   [6] check    ~(w0 ^ w1 ^ w2 ^ w3 ^ w4 ^ w5)
 *   [7..511] ~placeholder[7..511] (keeps every bit-column unique)
 *
 * An unpatched placeholder fails the magic/check test; the firmware then
 * never brings up the network (identity_load returns 0).
 */
#ifndef IDENTITY_H
#define IDENTITY_H

#include <stdint.h>
#include <generated/mem.h>

#define IDENTITY_MAGIC   0x4D524749u
#define IDENTITY_VERSION 1u

struct board_identity {
    uint32_t board_id;
    uint8_t  ip[4];
    uint8_t  mac[6];
};

extern struct board_identity board_identity;

/* Returns 1 and fills board_identity if the ROM holds a valid identity. */
static inline int identity_load(void)
{
    volatile const uint32_t *w = (volatile const uint32_t *)IDENTITY_BASE;
    uint32_t v[7];
    for (int i = 0; i < 7; i++)
        v[i] = w[i];
    if (v[0] != IDENTITY_MAGIC || v[1] != IDENTITY_VERSION)
        return 0;
    if (v[6] != ~(v[0] ^ v[1] ^ v[2] ^ v[3] ^ v[4] ^ v[5]))
        return 0;
    if (v[4] & 0xFFFF0000u)
        return 0;
    board_identity.board_id = v[2];
    for (int i = 0; i < 4; i++)
        board_identity.ip[i] = (uint8_t)(v[3] >> (24 - 8 * i));
    board_identity.mac[0] = (uint8_t)(v[4] >> 8);
    board_identity.mac[1] = (uint8_t)v[4];
    for (int i = 0; i < 4; i++)
        board_identity.mac[2 + i] = (uint8_t)(v[5] >> (24 - 8 * i));
    return 1;
}

#endif
