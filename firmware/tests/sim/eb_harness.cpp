// Cycle driver for the Etherbone platform's Verilator model (see vsim.py).
//
// Three clocks: sys (also "etherbone"), eth (eth_rx = eth_tx, the RMII
// REF_CLK) and user, each with its own period and phase in picoseconds. The
// wire side is paced like a 100 Mbit/s RMII PHY on a 50 MHz REF_CLK: one
// byte every 4 eth cycles in each direction, 12 byte times of idle after
// each received frame. Frames to receive are queued by the caller; frames
// the board sends are collected whole. Plain C ABI for ctypes.
#include <cstdint>
#include <cstring>
#include <deque>
#include <vector>
#include "Vtop.h"
#include "verilated.h"
#if VM_TRACE
#include "verilated_vcd_c.h"
#endif

struct Clk { uint64_t half, next; int level; };

struct Sim {
    VerilatedContext* ctx;
    Vtop* top;
    Clk sys, eth, user;
    uint64_t now = 0, eth_cycles = 0;
    std::deque<std::vector<uint8_t>> rxq;  // frames to receive
    size_t rx_pos = 0;
    int rx_sub = 0, rx_ifg = 0;
    bool rx_active = false;
    std::vector<uint8_t> txbuf;
    std::deque<std::vector<uint8_t>> txq;  // frames the board sent
    int tx_phase = 0;
    uint64_t tx_stall_until = 0;  // hold tx_ready low until this eth cycle
    // LiteEthPHYRMIITX takes a byte every 4th cycle and drives TX_EN from
    // its converter: a byte slot with tx_valid low inside a frame drops
    // TX_EN, so the frame on the wire is cut short and the link partner
    // discards it (bad FCS). Such frames are counted and not delivered.
    bool tx_gap = false;
    uint64_t tx_gaps = 0, tx_broken = 0;
#if VM_TRACE
    VerilatedVcdC* tfp = nullptr;
#endif
};

static void dump(Sim* s) {
#if VM_TRACE
    if (s->tfp) s->tfp->dump(s->now);
#endif
}

// Inputs for the next eth cycle, set just after a rising edge.
static void eth_inputs(Sim* s) {
    Vtop* t = s->top;
    // RX: one byte every 4 cycles; valid for one cycle per byte.
    t->rx_valid = 0;
    if (!s->rx_active && s->rx_ifg == 0 && !s->rxq.empty()) {
        s->rx_active = true; s->rx_pos = 0; s->rx_sub = 0;
    }
    if (s->rx_active) {
        if (s->rx_sub == 0) {
            auto& f = s->rxq.front();
            t->rx_valid = 1;
            t->rx_data = f[s->rx_pos];
            t->rx_last = (s->rx_pos + 1 == f.size());
        }
        if (++s->rx_sub == 4) {
            s->rx_sub = 0;
            if (++s->rx_pos == s->rxq.front().size()) {
                s->rxq.pop_front(); s->rx_active = false; s->rx_ifg = 12 * 4;
            }
        }
    } else if (s->rx_ifg > 0) {
        s->rx_ifg--;
    }
    // TX: ready one cycle in four.
    s->tx_phase = (s->tx_phase + 1) & 3;
    t->tx_ready = (s->tx_phase == 0 && s->eth_cycles >= s->tx_stall_until) ? 1 : 0;
}

static void step(Sim* s) {
    Vtop* t = s->top;
    uint64_t n = s->sys.next;
    if (s->eth.next < n) n = s->eth.next;
    if (s->user.next < n) n = s->user.next;
    s->now = n;
    bool eth_rise = false;
    if (s->eth.next == n && !s->eth.level) {
        eth_rise = true;
        // Sample the TX handshake before the edge.
        if (t->tx_valid && t->tx_ready) {
            s->txbuf.push_back(t->tx_data);
            if (t->tx_last) {
                if (s->tx_gap) s->tx_broken++;
                else s->txq.push_back(s->txbuf);
                s->txbuf.clear();
                s->tx_gap = false;
            }
        } else if (t->tx_ready && !s->txbuf.empty()) {
            s->tx_gap = true;  // underflow inside a frame
            s->tx_gaps++;
        }
    }
    if (s->sys.next == n)  { s->sys.level ^= 1;  s->sys.next += s->sys.half; }
    if (s->eth.next == n)  { s->eth.level ^= 1;  s->eth.next += s->eth.half; }
    if (s->user.next == n) { s->user.level ^= 1; s->user.next += s->user.half; }
    t->sys_clk = s->sys.level;
    t->etherbone_clk = s->sys.level;
    t->eth_rx_clk = s->eth.level;
    t->eth_tx_clk = s->eth.level;
    t->user_clk = s->user.level;
    t->eval();
    if (eth_rise) {
        s->eth_cycles++;
        bool rst = s->eth_cycles < 8;
        t->sys_rst = rst; t->etherbone_rst = rst; t->eth_rx_rst = rst;
        t->eth_tx_rst = rst; t->user_rst = rst;
        eth_inputs(s);
        t->eval();
    }
    dump(s);
}

extern "C" {

void* eb_new(uint64_t sys_ps, uint64_t eth_ps, uint64_t eth_phase_ps,
             uint64_t user_ps, uint64_t user_phase_ps, const char* trace) {
    Sim* s = new Sim();
    s->ctx = new VerilatedContext();
    s->top = new Vtop(s->ctx);
    s->sys = {sys_ps / 2, sys_ps / 2, 0};
    s->eth = {eth_ps / 2, eth_phase_ps + eth_ps / 2, 0};
    s->user = {user_ps / 2, user_phase_ps + user_ps / 2, 0};
#if VM_TRACE
    if (trace && *trace) {
        s->ctx->traceEverOn(true);
        s->tfp = new VerilatedVcdC();
        s->top->trace(s->tfp, 99);
        s->tfp->open(trace);
    }
#else
    (void)trace;
#endif
    Vtop* t = s->top;
    t->sys_rst = 1; t->etherbone_rst = 1; t->eth_rx_rst = 1; t->eth_tx_rst = 1; t->user_rst = 1;
    t->rx_valid = 0; t->tx_ready = 0; t->hang = 0;
    t->eval();
    return s;
}

void eb_free(void* p) {
    Sim* s = (Sim*)p;
#if VM_TRACE
    if (s->tfp) { s->tfp->close(); delete s->tfp; }
#endif
    s->top->final();
    delete s->top; delete s->ctx; delete s;
}

void eb_push(void* p, const uint8_t* data, int len) {
    ((Sim*)p)->rxq.emplace_back(data, data + len);
}

// Frames queued or being received.
int eb_rx_pending(void* p) {
    Sim* s = (Sim*)p;
    return (int)s->rxq.size() + (s->rx_ifg > 0 ? 1 : 0);
}

// Run up to `cycles` eth cycles; stop early once a sent frame is complete.
int eb_run(void* p, int cycles) {
    Sim* s = (Sim*)p;
    uint64_t end = s->eth_cycles + (uint64_t)cycles;
    while (s->eth_cycles < end && s->txq.empty()) step(s);
    return (int)s->txq.size();
}

int eb_pop_tx(void* p, uint8_t* buf, int maxlen) {
    Sim* s = (Sim*)p;
    if (s->txq.empty()) return -1;
    auto f = s->txq.front(); s->txq.pop_front();
    int n = (int)f.size() < maxlen ? (int)f.size() : maxlen;
    memcpy(buf, f.data(), n);
    return n;
}

uint64_t eb_cycles(void* p) { return ((Sim*)p)->eth_cycles; }
void eb_set_hang(void* p, int v) { ((Sim*)p)->top->hang = v; }
void eb_stall_tx(void* p, uint64_t until) { ((Sim*)p)->tx_stall_until = until; }
uint64_t eb_tx_gaps(void* p) { return ((Sim*)p)->tx_gaps; }
uint64_t eb_tx_broken(void* p) { return ((Sim*)p)->tx_broken; }

}
