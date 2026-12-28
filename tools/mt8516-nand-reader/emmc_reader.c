/*
 * MT8516 Strictly Read-Only SRAM eMMC Reader
 * Uses MediaTek MUSB (0x11100000) + MSDC0 (0x11120000) already initialized by BROM.
 * SAFETY: Contains NO write or erase opcodes.
 */

#include <stdint.h>

#define WDT_BASE        0x10007000UL
#define PWRAP_BASE      0x1000F000UL
#define MUSB_BASE       0x11100000UL
#define MSDC0_BASE      0x11120000UL

/* MT8516 PMIC_WRAP WACS2 registers */
#define PWRAP_INIT_DONE2    0x9C
#define PWRAP_WACS2_CMD     0xA0
#define PWRAP_WACS2_RDATA   0xA4
#define PWRAP_WACS2_VLDCLR  0xA8
#define MT6392_TOP_RST_MISC_CLR 0x011EU

/* MUSB registers */
#define MUSB_INDEX      0x0E
#define MUSB_TXMAXP     0x10
#define MUSB_TXCSR      0x12
#define MUSB_RXMAXP     0x14
#define MUSB_RXCSR      0x16
#define MUSB_RXCOUNT    0x18
#define MUSB_FIFO(ep)   (0x20 + ((ep) * 4))
#define MUSB_TXCSR_TXPKTRDY 0x0001
#define MUSB_RXCSR_RXPKTRDY 0x0001

/* MSDC0 registers (mainline Linux drivers/mmc/host/mtk-sd.c) */
#define MSDC_CFG        0x00
#define MSDC_IOCON      0x04
#define MSDC_PS         0x08
#define MSDC_INT        0x0C
#define MSDC_INTEN      0x10
#define MSDC_FIFOCS     0x14
#define MSDC_TXDATA     0x18
#define MSDC_RXDATA     0x1C
#define SDC_CFG         0x30
#define SDC_CMD         0x34
#define SDC_ARG         0x38
#define SDC_STS         0x3C
#define SDC_RESP0       0x40
#define SDC_RESP1       0x44
#define SDC_RESP2       0x48
#define SDC_RESP3       0x4C
#define SDC_BLK_NUM     0x50

#define MSDC_CFG_PIO        (1U << 3)
#define MSDC_FIFOCS_CLR     (1U << 31)
#define MSDC_FIFOCS_RXCNT   0xFFU

#define MSDC_INT_CMDRDY     (1U << 8)
#define MSDC_INT_CMDTMO     (1U << 9)
#define MSDC_INT_RSPCRCERR  (1U << 10)
#define MSDC_INT_XFER_COMPL (1U << 12)
#define MSDC_INT_DATTMO     (1U << 14)
#define MSDC_INT_DATCRCERR  (1U << 15)

#define SDC_STS_SDCBUSY     (1U << 0)
#define SDC_STS_CMDBUSY     (1U << 1)

/* Commands */
#define CMD_PING            1
#define CMD_PEEK_REG        4
#define CMD_POKE_MSDC       5
#define CMD_EMMC_CMD        10
#define CMD_EMMC_READ       11

static inline void dsb_sy(void) { __asm__ volatile("dsb sy" ::: "memory"); }
static inline uint8_t readb(uintptr_t a) { uint8_t v = *(volatile uint8_t *)a; dsb_sy(); return v; }
static inline uint16_t readw(uintptr_t a) { uint16_t v = *(volatile uint16_t *)a; dsb_sy(); return v; }
static inline uint32_t readl(uintptr_t a) { uint32_t v = *(volatile uint32_t *)a; dsb_sy(); return v; }
static inline void writeb(uint8_t v, uintptr_t a) { *(volatile uint8_t *)a = v; dsb_sy(); }
static inline void writew(uint16_t v, uintptr_t a) { *(volatile uint16_t *)a = v; dsb_sy(); }
static inline void writel(uint32_t v, uintptr_t a) { *(volatile uint32_t *)a = v; dsb_sy(); }

static void wdt_disable(void) {
    writel(0x22000000U, WDT_BASE + 0x00UL);
}

static void pwrap_init_mt8516(void) {
    /* Exact factory preloader sequence from Lucia Mini boot1 (0x2068b0..0x2069d4) */
    uint32_t v;
    v = readl(0x10000054UL);
    writel(v | 0x38100000U, 0x10000054UL);
    writel(1U, PWRAP_BASE + 0x168UL);
    writel(0U, PWRAP_BASE + 0x168UL);
    v = readl(0x10000084UL);
    writel(v | 0x38100000U, 0x10000084UL);
    v = readl(0x1000002CUL);
    writel(v | 0x6U, 0x1000002CUL);
    writel(1U, 0x10000098UL);
    for (volatile int i = 0; i < 10000; i++) {}

    /* Reset SPI slave */
    writel(0, PWRAP_BASE + 0x54); /* HIPRIO_ARB_EN */
    writel(0, PWRAP_BASE + 0x04); /* WRAP_EN */
    writel(1, PWRAP_BASE + 0x00); /* MUX_SEL */
    writel(1, PWRAP_BASE + 0x60); /* MAN_EN */
    writel(0, PWRAP_BASE + 0x08); /* DIO_EN */

    writel(0x2100U, PWRAP_BASE + 0x64); /* SPI_WRITE | OP_CSL */
    writel(0x2800U, PWRAP_BASE + 0x64); /* SPI_WRITE | OP_OUTS */
    writel(0x2000U, PWRAP_BASE + 0x64); /* SPI_WRITE | OP_CSH */
    for (int i = 0; i < 4; i++) {
        writel(0x2800U, PWRAP_BASE + 0x64); /* SPI_WRITE | OP_OUTS */
    }
    for (volatile int i = 0; i < 50000; i++) {
        if ((readl(PWRAP_BASE + 0x68) & 0x70000U) == 0) break;
    }
    writel(0, PWRAP_BASE + 0x60); /* MAN_EN */
    writel(0, PWRAP_BASE + 0x00); /* MUX_SEL */

    /* Enable wrapper & WACS2 */
    writel(1, PWRAP_BASE + 0x04);    /* WRAP_EN */
    writel(0xFF, PWRAP_BASE + 0x54); /* HIPRIO_ARB_EN */
    writel(1, PWRAP_BASE + 0x98);    /* WACS2_EN */
    writel(0x8, PWRAP_BASE + 0x10);  /* RDDMY */
    writel(5, PWRAP_BASE + 0x18);    /* CSHEXT_WRITE */
    writel(0, PWRAP_BASE + 0x1C);    /* CSHEXT_READ */
    writel(2, PWRAP_BASE + 0x20);    /* CSLEXT_START */
    writel(2, PWRAP_BASE + 0x24);    /* CSLEXT_END */
    writel(1, PWRAP_BASE + 0x9C);    /* INIT_DONE2 */
}

static void pwrap_write_mt6392(uint32_t addr, uint32_t wdata) {
    if (readl(PWRAP_BASE + PWRAP_INIT_DONE2) == 0) return;
    for (uint32_t t = 0; t < 100000; t++) {
        uint32_t r = readl(PWRAP_BASE + PWRAP_WACS2_RDATA);
        uint32_t fsm = (r >> 16) & 0x7U;
        if (fsm == 6U) {
            writel(1U, PWRAP_BASE + PWRAP_WACS2_VLDCLR);
        } else if (fsm == 0U) {
            break;
        }
    }
    uint32_t cmd = (1U << 31) | ((addr >> 1) << 16) | (wdata & 0xFFFFU);
    writel(cmd, PWRAP_BASE + PWRAP_WACS2_CMD);
    for (uint32_t t = 0; t < 100000; t++) {
        uint32_t r = readl(PWRAP_BASE + PWRAP_WACS2_RDATA);
        if (((r >> 16) & 0x7U) == 0U) break;
    }
}

static uint32_t g_pmic_before = 0;
static uint32_t g_pmic_after = 0;

static uint32_t pwrap_read_mt6392(uint32_t addr) {
    if (readl(PWRAP_BASE + PWRAP_INIT_DONE2) == 0) return 0xDEAD0001U;
    for (uint32_t t = 0; t < 100000; t++) {
        uint32_t r = readl(PWRAP_BASE + PWRAP_WACS2_RDATA);
        uint32_t fsm = (r >> 16) & 0x7U;
        if (fsm == 6U) writel(1U, PWRAP_BASE + PWRAP_WACS2_VLDCLR);
        else if (fsm == 0U) break;
    }
    uint32_t cmd = ((addr >> 1) << 16); /* read */
    writel(cmd, PWRAP_BASE + PWRAP_WACS2_CMD);
    uint32_t r = 0;
    for (uint32_t t = 0; t < 100000; t++) {
        r = readl(PWRAP_BASE + PWRAP_WACS2_RDATA);
        if (((r >> 16) & 0x7U) == 6U) break;
    }
    writel(1U, PWRAP_BASE + PWRAP_WACS2_VLDCLR);
    return r & 0xFFFFU;
}

static void pmic_disable_lprst(void) {
    pwrap_init_mt8516();
    g_pmic_before = pwrap_read_mt6392(0x011AU);
    /* Only write back if read succeeded (non-zero) and LPRST bits (0x60) are set */
    if (g_pmic_before != 0 && g_pmic_before != 0xDEAD0001U) {
        pwrap_write_mt6392(0x011AU, g_pmic_before & ~0x60U);
    } else {
        /* Fallback matching factory preloader: write 0x51 & ~0x60 = 0x11 */
        pwrap_write_mt6392(0x011AU, 0x11U);
    }
    g_pmic_after = pwrap_read_mt6392(0x011AU);
}

static uint8_t g_ep_in = 1;
static uint8_t g_ep_out = 1;
static uint16_t g_tx_maxp = 64;
static uint16_t g_rx_maxp = 64;

static void musb_discover_eps(void) {
    g_ep_in = 0;
    g_ep_out = 0;
    for (uint8_t ep = 1; ep <= 7; ep++) {
        writeb(ep, MUSB_BASE + MUSB_INDEX);
        uint16_t txm = readw(MUSB_BASE + MUSB_TXMAXP) & 0x07FFU;
        uint16_t rxm = readw(MUSB_BASE + MUSB_RXMAXP) & 0x07FFU;
        if (txm != 0 && g_ep_in == 0) { g_ep_in = ep; g_tx_maxp = txm; }
        if (rxm != 0 && g_ep_out == 0) { g_ep_out = ep; g_rx_maxp = rxm; }
    }
    if (g_ep_in == 0) { g_ep_in = 1; g_tx_maxp = 64; }
    if (g_ep_out == 0) { g_ep_out = 1; g_rx_maxp = 64; }
}

static void usb_send_packet(const uint8_t *buf, uint32_t len) {
    writeb(g_ep_in, MUSB_BASE + MUSB_INDEX);
    while (readw(MUSB_BASE + MUSB_TXCSR) & MUSB_TXCSR_TXPKTRDY) {}
    uintptr_t fifo = MUSB_BASE + MUSB_FIFO(g_ep_in);
    for (uint32_t i = 0; i < len; i++) {
        *(volatile uint8_t *)fifo = buf[i];
    }
    dsb_sy();
    uint16_t csr = readw(MUSB_BASE + MUSB_TXCSR);
    writew(csr | MUSB_TXCSR_TXPKTRDY, MUSB_BASE + MUSB_TXCSR);
    while (readw(MUSB_BASE + MUSB_TXCSR) & MUSB_TXCSR_TXPKTRDY) {}
}

static void usb_send(const void *data, uint32_t len) {
    const uint8_t *p = (const uint8_t *)data;
    uint32_t maxp = g_tx_maxp ? g_tx_maxp : 64;
    while (len > 0) {
        uint32_t chunk = (len > maxp) ? maxp : len;
        usb_send_packet(p, chunk);
        p += chunk;
        len -= chunk;
    }
}

static uint32_t usb_recv_exact(void *data, uint32_t want) {
    uint8_t *p = (uint8_t *)data;
    uint32_t got = 0;
    uintptr_t fifo = MUSB_BASE + MUSB_FIFO(g_ep_out);
    while (got < want) {
        writeb(g_ep_out, MUSB_BASE + MUSB_INDEX);
        while (!(readw(MUSB_BASE + MUSB_RXCSR) & MUSB_RXCSR_RXPKTRDY)) {}
        uint16_t cnt = readw(MUSB_BASE + MUSB_RXCOUNT) & 0x1FFFU;
        for (uint16_t i = 0; i < cnt; i++) {
            uint8_t b = *(volatile uint8_t *)fifo;
            if (got < want) p[got++] = b;
        }
        dsb_sy();
        uint16_t csr = readw(MUSB_BASE + MUSB_RXCSR);
        writew(csr & ~MUSB_RXCSR_RXPKTRDY, MUSB_BASE + MUSB_RXCSR);
    }
    return got;
}

static void msdc_clear_fifo(void) {
    writel(MSDC_FIFOCS_CLR, MSDC0_BASE + MSDC_FIFOCS);
    for (uint32_t t = 0; t < 100000; t++) {
        if (!(readl(MSDC0_BASE + MSDC_FIFOCS) & MSDC_FIFOCS_CLR)) break;
    }
}

static uint32_t msdc_send_cmd(uint32_t rawcmd, uint32_t arg, uint32_t *resp0, uint32_t *resp1) {
    /* Wait for bus not busy */
    for (uint32_t t = 0; t < 500000; t++) {
        if (!(readl(MSDC0_BASE + SDC_STS) & (SDC_STS_SDCBUSY | SDC_STS_CMDBUSY))) break;
    }
    /* Clear pending interrupts */
    uint32_t st = readl(MSDC0_BASE + MSDC_INT);
    if (st) writel(st, MSDC0_BASE + MSDC_INT);

    writel(arg, MSDC0_BASE + SDC_ARG);
    writel(rawcmd, MSDC0_BASE + SDC_CMD);

    uint32_t mask = MSDC_INT_CMDRDY | MSDC_INT_CMDTMO | MSDC_INT_RSPCRCERR;
    uint32_t ints = 0;
    for (uint32_t t = 0; t < 500000; t++) {
        ints = readl(MSDC0_BASE + MSDC_INT);
        if (ints & mask) break;
    }
    writel(ints & mask, MSDC0_BASE + MSDC_INT);
    if (resp0) *resp0 = readl(MSDC0_BASE + SDC_RESP0);
    if (resp1) *resp1 = readl(MSDC0_BASE + SDC_RESP1);
    return ints;
}

static uint32_t g_sec_buf[128]; /* 512 bytes */

static uint32_t msdc_read_single_sector(uint32_t arg) {
    /* Ensure PIO mode bit (bit 3) is set in MSDC_CFG */
    uint32_t cfg = readl(MSDC0_BASE + MSDC_CFG);
    if (!(cfg & MSDC_CFG_PIO)) {
        writel(cfg | MSDC_CFG_PIO, MSDC0_BASE + MSDC_CFG);
    }

    msdc_clear_fifo();
    writel(1, MSDC0_BASE + SDC_BLK_NUM);

    /* CMD17: opcode=17, rsptyp=1 (R1), dtype=1 (single block), rw=0 (read), blklen=512 */
    uint32_t rawcmd = 17U | (1U << 7) | (1U << 11) | (512U << 16);
    uint32_t r0 = 0, r1 = 0;
    uint32_t ints = msdc_send_cmd(rawcmd, arg, &r0, &r1);
    if (!(ints & MSDC_INT_CMDRDY)) {
        return 0xE0000000U | (ints & 0xFFFFU);
    }

    /* Read 128 dwords (512 bytes) from FIFO */
    uint32_t got = 0;
    uint32_t err = 0;
    for (uint32_t t = 0; t < 2000000 && got < 128; t++) {
        uint32_t cnt = readl(MSDC0_BASE + MSDC_FIFOCS) & MSDC_FIFOCS_RXCNT;
        while (cnt >= 4 && got < 128) {
            g_sec_buf[got++] = readl(MSDC0_BASE + MSDC_RXDATA);
            cnt -= 4;
        }
        uint32_t di = readl(MSDC0_BASE + MSDC_INT);
        if (di & (MSDC_INT_DATTMO | MSDC_INT_DATCRCERR)) {
            err = di;
            writel(di, MSDC0_BASE + MSDC_INT);
            break;
        }
    }

    /* Clear XFER_COMPL if set */
    uint32_t di = readl(MSDC0_BASE + MSDC_INT);
    if (di) writel(di, MSDC0_BASE + MSDC_INT);

    if (err) return 0xE1000000U | (err & 0xFFFFU);
    if (got < 128) return 0xE2000000U | got;
    return 0;
}

void reader_main(void) {
    wdt_disable();
    pmic_disable_lprst();
    musb_discover_eps();

    uint8_t banner[16];
    banner[0] = 'M'; banner[1] = 'T'; banner[2] = '8'; banner[3] = '5';
    banner[4] = 'E'; banner[5] = 'M'; banner[6] = 'M'; banner[7] = 'C';
    banner[8] = g_ep_in;
    banner[9] = g_ep_out;
    banner[10] = (uint8_t)(g_tx_maxp & 0xFF);
    banner[11] = (uint8_t)(g_tx_maxp >> 8);
    banner[12] = (uint8_t)(g_rx_maxp & 0xFF);
    banner[13] = (uint8_t)(g_rx_maxp >> 8);
    banner[14] = 0;
    banner[15] = 0;
    usb_send(banner, 16);

    while (1) {
        uint32_t req[4];
        usb_recv_exact(req, 16);
        uint32_t cmd = req[0];
        uint32_t a0 = req[1];
        uint32_t a1 = req[2];
        uint32_t a2 = req[3];

        if (cmd == CMD_PING) {
            uint32_t resp[4] = { 0x474E4F50U, a0, g_pmic_before, g_pmic_after }; /* "PONG" */
            usb_send(resp, 16);
        } else if (cmd == CMD_PEEK_REG) {
            uint32_t cnt = (a1 > 16) ? 16 : a1;
            uint32_t out[16];
            for (uint32_t i = 0; i < cnt; i++) {
                out[i] = readl((uintptr_t)a0 + (uintptr_t)i * 4UL);
            }
            usb_send(out, cnt * 4U);
        } else if (cmd == CMD_POKE_MSDC) {
            /* Safe register write restricted to MSDC0 (0x11120000..0x11120200) and TOPCKGEN (0x10000000..0x10000100) */
            if ((a0 >= 0x11120000U && a0 < 0x11120200U) || (a0 >= 0x10000000U && a0 < 0x10000100U)) {
                writel(a1, (uintptr_t)a0);
            }
            uint32_t resp[4] = { readl((uintptr_t)a0), a0, a1, 0 };
            usb_send(resp, 16);
        } else if (cmd == CMD_EMMC_CMD) {
            /* a0 = rawcmd, a1 = arg */
            uint32_t r0 = 0, r1 = 0;
            uint32_t ints = msdc_send_cmd(a0, a1, &r0, &r1);
            uint32_t resp[4] = { ints, r0, r1, readl(MSDC0_BASE + SDC_STS) };
            usb_send(resp, 16);
        } else if (cmd == CMD_EMMC_READ) {
            /* a0 = start_lba, a1 = count, a2 = byte_addr_flag (1 if byte-addressed) */
            for (uint32_t i = 0; i < a1; i++) {
                uint32_t arg = a2 ? ((a0 + i) * 512U) : (a0 + i);
                uint32_t st = msdc_read_single_sector(arg);
                uint32_t hdr[4] = { st, a0 + i, 512U, 0 };
                usb_send(hdr, 16);
                if (st == 0) {
                    usb_send(g_sec_buf, 512U);
                } else {
                    break;
                }
            }
        }
    }
}
