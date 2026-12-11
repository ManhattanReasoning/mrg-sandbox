/*
 * phy.h -- bring the LAN8720A Ethernet PHY up at 100 Mbit full duplex.
 *
 * The LAN8720A latches its MODE[2:0] straps at power-up. On the boards they
 * read 000: 10BASE-T half duplex, auto-negotiation off (BMCR = 0x0000,
 * SMSC mode register 18 = 0x6001, speed indication reg 31 = 0x0044). The MAC
 * neither does collision detection nor needs half duplex, and 10 Mbit/s
 * caps every reply at ~1.2 MB/s. So at boot, if auto-negotiation is off,
 * phy_init() sets MODE = 111 ("all capable, auto-negotiation enabled") in
 * register 18, keeping the PHY address, soft-resets the PHY (BMCR = 0x8000,
 * which reloads the mode), and waits up to PHY_LINK_WAIT_MS for the link.
 * The switch then negotiates 100/full. The PHY keeps this until it loses
 * power (a reflash doesn't reset it), so later boots find auto-negotiation
 * on and change nothing.
 *
 * Never hangs boot: no PHY answering (all-ones reads) or no link in time
 * just leaves things as they are.
 *
 * Header-only so the decision logic runs in a native test: the includer
 * defines PHY_MDIO_READ(addr, reg), PHY_MDIO_WRITE(addr, reg, value) and
 * PHY_NOW_MS() (a millisecond clock) first.
 */
#ifndef PHY_H
#define PHY_H

#include <stdint.h>

#if !defined(PHY_MDIO_READ) || !defined(PHY_MDIO_WRITE) || !defined(PHY_NOW_MS)
#error "define PHY_MDIO_READ, PHY_MDIO_WRITE and PHY_NOW_MS before including phy.h"
#endif

#define PHY_REG_BMCR     0u
#define PHY_REG_BMSR     1u
#define PHY_REG_ID1      2u
#define PHY_REG_MODE     18u      /* SMSC special modes: MODE[7:5], PHYAD[4:0] */
#define PHY_REG_SPECIAL  31u      /* SMSC special control/status: speed [4:2] */

#define PHY_BMCR_RESET   0x8000u
#define PHY_BMCR_ANEN    0x1000u
#define PHY_BMSR_LINK    0x0004u
#define PHY_MODE_ALL     0x00E0u  /* MODE = 111: all capable, auto-negotiate */
#define PHY_ID1_SMSC     0x0007u

#ifndef PHY_LINK_WAIT_MS
#define PHY_LINK_WAIT_MS 3000u
#endif

/* Link state, as reported in OP_INFO's fifth word (wb_engine.h):
 * bits 2:0 = reg 31 speed indication (1 = 10 half, 5 = 10 full,
 * 2 = 100 half, 6 = 100 full; 0 = unknown), bit 3 = link up,
 * bit 4 = phy_init() switched auto-negotiation on at this boot,
 * bit 5 = no PHY answered, bits 12:8 = PHY address. */
#define PHY_STATE_LINK     (1u << 3)
#define PHY_STATE_FIXED    (1u << 4)
#define PHY_STATE_NO_PHY   (1u << 5)

/* The PHY's address, found by its ID register; -1 if none answers. Tries
 * address 1 (the boards' strap) first. */
static inline int phy_find(void)
{
    if (PHY_MDIO_READ(1u, PHY_REG_ID1) == PHY_ID1_SMSC)
        return 1;
    for (uint32_t a = 0; a < 32; a++)
        if (a != 1 && PHY_MDIO_READ(a, PHY_REG_ID1) == PHY_ID1_SMSC)
            return (int)a;
    return -1;
}

/* What to write to register 18 to turn auto-negotiation on, given BMCR and
 * register 18 as read; 0 if nothing should change (auto-negotiation already
 * on, or a read that looks like no PHY). */
static inline uint32_t phy_mode_fix(uint32_t bmcr, uint32_t mode)
{
    if (bmcr == 0xFFFFu || mode == 0xFFFFu)
        return 0;                              /* nothing answering */
    if (bmcr & PHY_BMCR_ANEN)
        return 0;                              /* already negotiating */
    return (mode & 0xFFFFu) | PHY_MODE_ALL;    /* keep PHYAD and the rest */
}

/* Speed code 1/2/5/6 from register 31; 0 if it doesn't look like one. */
static inline uint32_t phy_speed(uint32_t special)
{
    uint32_t s = (special >> 2) & 7u;
    return (s == 1 || s == 2 || s == 5 || s == 6) ? s : 0;
}

/* 1 if the link runs at 100 Mbit/s. */
static inline int phy_is_100(uint32_t state)
{
    return (state & 2u) != 0;
}

static inline int phy_link_up(int addr)
{
    (void)PHY_MDIO_READ((uint32_t)addr, PHY_REG_BMSR);   /* link bit latches low */
    return (PHY_MDIO_READ((uint32_t)addr, PHY_REG_BMSR) & PHY_BMSR_LINK) != 0;
}

/* Do it; returns the link state word (PHY_STATE_* and the speed code). */
static inline uint32_t phy_init(void)
{
    int addr = phy_find();
    if (addr < 0)
        return PHY_STATE_NO_PHY;
    uint32_t a = (uint32_t)addr, state = a << 8;
    uint32_t fix = phy_mode_fix(PHY_MDIO_READ(a, PHY_REG_BMCR),
                                PHY_MDIO_READ(a, PHY_REG_MODE));
    if (fix) {
        PHY_MDIO_WRITE(a, PHY_REG_MODE, fix);
        PHY_MDIO_WRITE(a, PHY_REG_BMCR, PHY_BMCR_RESET);
        state |= PHY_STATE_FIXED;
        uint32_t t0 = PHY_NOW_MS();
        while (!phy_link_up(addr) && PHY_NOW_MS() - t0 < PHY_LINK_WAIT_MS)
            ;
    }
    if (phy_link_up(addr))
        state |= PHY_STATE_LINK;
    return state | phy_speed(PHY_MDIO_READ(a, PHY_REG_SPECIAL));
}

#endif /* PHY_H */
