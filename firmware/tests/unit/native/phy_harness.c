/* Native harness for firmware/sw/phy.h (see test_phy.py).
 *
 * A fake LAN8720A at address PHY_ADDR (env; -1: no PHY, reads all ones).
 * Registers start from env BMCR / MODE / SPECIAL. A write of BMCR reset
 * applies MODE[7:5]: 111 turns auto-negotiation on, and the link comes up
 * at LINK_AFTER ms (env; -1 never) at the speed in env NEG_SPECIAL.
 * The clock advances 1 ms per MDIO read. Prints the state word and the
 * register writes.
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

static int phy_addr;
static uint32_t regs[32], now, link_at = 0xFFFFFFFFu, neg_special;
static long link_after;

static uint32_t rd(uint32_t a, uint32_t r)
{
    now++;
    if (phy_addr < 0 || a != (uint32_t)phy_addr) return 0xFFFF;
    if (r == 1) return (now >= link_at) ? 0x7809 | 0x4 : 0x7809;
    if (r == 31 && now >= link_at) return neg_special;
    return regs[r];
}
static void wr(uint32_t a, uint32_t r, uint32_t v)
{
    printf("W %u %u %04x\n", a, r, v);
    if (phy_addr < 0 || a != (uint32_t)phy_addr) return;
    if (r == 0 && (v & 0x8000)) {
        if ((regs[18] & 0xE0) == 0xE0) {
            regs[0] = 0x1000;
            if (link_after >= 0) link_at = now + (uint32_t)link_after;
        }
        return;
    }
    regs[r] = v;
}
#define PHY_MDIO_READ(a, r) rd((a), (r))
#define PHY_MDIO_WRITE(a, r, v) wr((a), (r), (v))
#define PHY_NOW_MS() now
#include "phy.h"

static long env(const char *k, long d) { const char *v = getenv(k); return v ? strtol(v, 0, 0) : d; }

int main(void)
{
    phy_addr = (int)env("PHY_ADDR", 1);
    regs[0] = (uint32_t)env("BMCR", 0);
    regs[2] = 0x0007;
    regs[18] = (uint32_t)env("MODE", 0x6001);
    regs[31] = (uint32_t)env("SPECIAL", 0x0044);
    neg_special = (uint32_t)env("NEG_SPECIAL", 0x1058);
    link_after = env("LINK_AFTER", 50);
    if (env("LINK_NOW", 0)) link_at = 0;
    uint32_t s = phy_init();
    printf("state %x\nelapsed %u\n", s, now);
    return 0;
}
