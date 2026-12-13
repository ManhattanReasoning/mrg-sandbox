/*
 * lwipopts.h -- compile-time configuration for lwIP on VexRiscV bare metal.
 *
 * Every option here is deliberate.  Defaults are in lwip/src/include/lwip/opt.h.
 */
#ifndef LWIPOPTS_H
#define LWIPOPTS_H

/* ---- OS / threading ---------------------------------------------------- */
#define NO_SYS                  1   /* bare metal, no RTOS */
#define SYS_LIGHTWEIGHT_PROT    0   /* single core, no critical sections needed */

/* ---- APIs -------------------------------------------------------------- */
#define LWIP_SOCKET             0   /* disable BSD socket API */
#define LWIP_NETCONN            0   /* disable netconn API */

/* ---- Protocols --------------------------------------------------------- */
#define LWIP_TCP                1
#define LWIP_UDP                0   /* we only need TCP for this firmware */
#define LWIP_ICMP               1   /* keep ping working */
#define LWIP_ARP                1
#define LWIP_DHCP               0
#define LWIP_AUTOIP             0
#define LWIP_IGMP               0
#define LWIP_DNS                0
#define LWIP_RAW                0

/* ---- Memory ------------------------------------------------------------ */
/*
 * The VexRiscV SRAM is only 16 KB (0x4000).  Every byte counts.
 *
 * Budget breakdown (approximate):
 *   PBUF_POOL (4 * 1524 + pbuf overhead) ~6.2 KB  -- statically in BSS
 *   lwIP memp pools (PCBs, segments)     ~1.0 KB  -- statically in BSS
 *   MEM_SIZE heap                        ~1.0 KB  -- statically in BSS
 *   Bridge request buffer + TX ring      ~6.1 KB  -- statically in BSS
 *   Stack                                 rest (~1.6 KB; the build checks
 *                                         that at least 1 KB is left)
 *
 * The heap is small because the bridge sends without copying: response
 * bytes stay in its own TX ring (wb_engine.h) until acknowledged, and lwIP
 * allocates only the ~70-byte header pbuf of each segment (plus ARP, ACKs
 * and small pings) here. A copied full-size segment would need ~1.5 KB.
 */
#define MEM_LIBC_MALLOC         0
#define MEM_SIZE                1024

/*
 * VexRiscv (rv32i) traps on misaligned 32-bit accesses. lwIP's default
 * MEM_ALIGNMENT of 1 lets heap and pbuf payloads start at any byte offset,
 * which crashes the CPU on the first word-sized store into a packet buffer.
 */
#define MEM_ALIGNMENT           4

/*
 * PBUF_POOL_BUFSIZE = 1524 means one pbuf slot holds a full Ethernet frame
 * (1500 byte payload + 14 byte Ethernet header, rounded up).  This avoids
 * chaining pbufs for incoming frames and keeps the receive path simple.
 *
 * PBUF_POOL_SIZE = 4 gives 4 * (1524 - 54) = 5880 bytes of receive window
 * capacity, which is just enough to satisfy the TCP_WND sanity check below.
 */
/* One PBUF_ROM per queued segment (zero-copy writes reference the ring). */
#define MEMP_NUM_PBUF           16
#define MEMP_NUM_TCP_PCB        2
#define MEMP_NUM_TCP_PCB_LISTEN 1
#define MEMP_NUM_TCP_SEG        16
#define MEMP_NUM_NETBUF         0
#define MEMP_NUM_NETCONN        0
#define PBUF_POOL_SIZE          4
#define PBUF_POOL_BUFSIZE       1524

/* ---- TCP tuning -------------------------------------------------------- */
/*
 * TCP_WND must be <= PBUF_POOL_SIZE * (PBUF_POOL_BUFSIZE - 54 header bytes).
 * 4 * (1524 - 54) = 5880 >= TCP_WND = 4 * 1460 = 5840.  Passes by 40 bytes.
 * On a 10baseT link the window doesn't affect throughput anyway.
 */
/*
 * TCP_SND_BUF only caps what lwIP will queue; the bridge's 4 KB TX ring
 * (wb_engine.h) is the real bound on bytes in flight. Allowing ~3 segments
 * keeps one in flight while the peer acknowledges the two before it.
 */
#define TCP_MSS                 1460
#define TCP_SND_BUF             (3 * TCP_MSS)
#define TCP_SND_QUEUELEN        (4 * TCP_SND_BUF / TCP_MSS)
#define TCP_WND                 (4 * TCP_MSS)

/* ---- Checksums --------------------------------------------------------- */
/*
 * Hardware preamble/CRC is present (CSR_ETHMAC_PREAMBLE_CRC_ADDR defined),
 * but IP/TCP checksums are still computed in software.  All four must stay on.
 */
#define CHECKSUM_GEN_IP         1
#define CHECKSUM_GEN_UDP        1
#define CHECKSUM_GEN_TCP        1
#define CHECKSUM_CHECK_IP       1
#define CHECKSUM_CHECK_UDP      1
#define CHECKSUM_CHECK_TCP      1

/* Sum 32 bits at a time (lwIP's algorithm 3): about half the work of the
 * default 16-bit loop on this 32-bit CPU, and every byte the bridge sends is
 * summed once. */
#define LWIP_CHKSUM_ALGORITHM   3

/* ---- IP reassembly ----------------------------------------------------- */
#define IP_REASSEMBLY           0   /* no fragmented packets expected; saves memp */
#define IP_FRAG                 0

/* ---- Misc -------------------------------------------------------------- */
#define LWIP_STATS              0   /* disable counters to save ROM */
#define LWIP_LOOPBACK_INTERFACE 0
#define LWIP_HAVE_LOOPIF        0
#define LWIP_NETIF_HOSTNAME     0

#endif
