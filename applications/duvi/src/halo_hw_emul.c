/* SPDX-License-Identifier: Apache-2.0 */
#include <zephyr/device.h>
#include <zephyr/drivers/emul.h>
#include <zephyr/drivers/i2c.h>
#include <zephyr/drivers/i2c_emul.h>
#include <zephyr/sys/util.h>
#include <errno.h>
#include <string.h>

/*
 * Zephyr I2C target emulators for Halo's real production device drivers:
 *   - bosch,bma580      (@ 0x18) 3-axis accelerometer + tap feature engine
 *   - qst,qmc6308       (@ 0x2c) 3-axis magnetometer
 *   - pixart,pag7982    (@ 0x40) 640x480 global-shutter optic sensor (banked regs)
 *   - ti,tps65132       (@ 0x3e) Dual-rail microdisplay bias PMIC
 */

typedef void (*emul_write_cb_t)(void *ctx, uint8_t reg, uint8_t val);

static int emul_reg_xfer(uint8_t *regs, size_t nregs, struct i2c_msg *msgs,
			 int num_msgs, emul_write_cb_t on_write, void *ctx)
{
	if (num_msgs < 1 || msgs[0].len < 1 || (msgs[0].flags & I2C_MSG_READ)) {
		return -EIO;
	}

	uint8_t reg = msgs[0].buf[0];

	if (num_msgs == 1) {
		for (uint32_t i = 1; i < msgs[0].len; i++) {
			uint8_t idx = (uint8_t)(reg + i - 1U);
			if (idx < nregs) {
				regs[idx] = msgs[0].buf[i];
				if (on_write) {
					on_write(ctx, idx, msgs[0].buf[i]);
				}
			}
		}
		return 0;
	}

	if (num_msgs != 2) {
		return -EIO;
	}

	if (msgs[1].flags & I2C_MSG_READ) {
		for (uint32_t i = 0; i < msgs[1].len; i++) {
			uint8_t idx = (uint8_t)(reg + i);
			msgs[1].buf[i] = (idx < nregs) ? regs[idx] : 0U;
		}
		return 0;
	}

	for (uint32_t i = 0; i < msgs[1].len; i++) {
		uint8_t idx = (uint8_t)(reg + i);
		if (idx < nregs) {
			regs[idx] = msgs[1].buf[i];
			if (on_write) {
				on_write(ctx, idx, msgs[1].buf[i]);
			}
		}
	}
	return 0;
}

/* ---------------- BMA580 (bosch,bma580 @ 0x18) ---------------- */
struct bma580_emul_data {
	uint8_t regs[256];
};

static void bma580_emul_reset(struct bma580_emul_data *d)
{
	memset(d->regs, 0, sizeof(d->regs));
	d->regs[0x00] = 0xC4U; /* BMA580_CHIP_ID */
	d->regs[0x02] = 0x0FU; /* BMA5_SENSOR_HEALTH_STATUS_MSK */
	/* Accel X=0, Y=0, Z=+16384 (+1.0g in 2G range), Temp=+2 -> 25 C */
	d->regs[0x18] = 0x00U;
	d->regs[0x19] = 0x00U;
	d->regs[0x1A] = 0x00U;
	d->regs[0x1B] = 0x00U;
	d->regs[0x1C] = 0x00U;
	d->regs[0x1D] = 0x40U;
	d->regs[0x1E] = 0x02U;
}

static int bma580_emul_xfer(const struct emul *target, struct i2c_msg *msgs,
			    int num_msgs, int addr)
{
	ARG_UNUSED(addr);
	struct bma580_emul_data *d = target->data;
	return emul_reg_xfer(d->regs, sizeof(d->regs), msgs, num_msgs, NULL, d);
}

static int bma580_emul_init(const struct emul *target, const struct device *parent)
{
	ARG_UNUSED(parent);
	bma580_emul_reset(target->data);
	return 0;
}

static const struct i2c_emul_api bma580_emul_api = {
	.transfer = bma580_emul_xfer,
};

/* ---------------- QMC6308 (qst,qmc6308 @ 0x2c) ---------------- */
struct qmc6308_emul_data {
	uint8_t regs[256];
};

static void qmc6308_emul_on_write(void *ctx, uint8_t reg, uint8_t val)
{
	ARG_UNUSED(val);
	struct qmc6308_emul_data *d = ctx;
	/* Keep DRDY bit set whenever mode/conf is updated */
	if (reg == 0x0AU) {
		d->regs[0x09] |= 0x01U;
	}
}

static void qmc6308_emul_reset(struct qmc6308_emul_data *d)
{
	memset(d->regs, 0, sizeof(d->regs));
	d->regs[0x00] = 0x80U; /* QMC6308_CHIP_ID */
	d->regs[0x09] = 0x01U; /* QMC6308_STATUS_DRDY_MASK */
	/* Simulated Earth field: X=500, Y=-250, Z=1500 LSB */
	d->regs[0x01] = 0xF4U;
	d->regs[0x02] = 0x01U;
	d->regs[0x03] = 0x06U;
	d->regs[0x04] = 0xFFU;
	d->regs[0x05] = 0xDCU;
	d->regs[0x06] = 0x05U;
}

static int qmc6308_emul_xfer(const struct emul *target, struct i2c_msg *msgs,
			     int num_msgs, int addr)
{
	ARG_UNUSED(addr);
	struct qmc6308_emul_data *d = target->data;
	return emul_reg_xfer(d->regs, sizeof(d->regs), msgs, num_msgs,
			     qmc6308_emul_on_write, d);
}

static int qmc6308_emul_init(const struct emul *target, const struct device *parent)
{
	ARG_UNUSED(parent);
	qmc6308_emul_reset(target->data);
	return 0;
}

static const struct i2c_emul_api qmc6308_emul_api = {
	.transfer = qmc6308_emul_xfer,
};

/* ---------------- PAG7982 (pixart,pag7982 @ 0x40) ---------------- */
struct pag7982_emul_data {
	uint8_t cur_bank;
	uint8_t banks[5][256];
};

static void pag7982_emul_on_write(void *ctx, uint8_t reg, uint8_t val)
{
	struct pag7982_emul_data *d = ctx;
	if (reg == 0xEFU) { /* BANK_SEL */
		d->cur_bank = (val < 5U) ? val : 0U;
	}
}

static void pag7982_emul_reset(struct pag7982_emul_data *d)
{
	memset(d, 0, sizeof(*d));
	d->banks[0][0x00] = 0x82U; /* PAG7982_ID_L */
	d->banks[0][0x01] = 0x79U; /* PAG7982_ID_H */
}

static int pag7982_emul_xfer(const struct emul *target, struct i2c_msg *msgs,
			     int num_msgs, int addr)
{
	ARG_UNUSED(addr);
	struct pag7982_emul_data *d = target->data;
	uint8_t b = (d->cur_bank < 5U) ? d->cur_bank : 0U;
	return emul_reg_xfer(d->banks[b], 256U, msgs, num_msgs,
			     pag7982_emul_on_write, d);
}

static int pag7982_emul_init(const struct emul *target, const struct device *parent)
{
	ARG_UNUSED(parent);
	pag7982_emul_reset(target->data);
	return 0;
}

static const struct i2c_emul_api pag7982_emul_api = {
	.transfer = pag7982_emul_xfer,
};

/* ---------------- TPS65132 (ti,tps65132 @ 0x3e) ---------------- */
struct tps65132_emul_data {
	uint8_t regs[256];
};

static void tps65132_emul_reset(struct tps65132_emul_data *d)
{
	memset(d->regs, 0, sizeof(d->regs));
	d->regs[0x00] = 0x0FU; /* 5.5 V default */
	d->regs[0x01] = 0x05U; /* -4.5 V default */
}

static int tps65132_emul_xfer(const struct emul *target, struct i2c_msg *msgs,
			      int num_msgs, int addr)
{
	ARG_UNUSED(addr);
	struct tps65132_emul_data *d = target->data;
	return emul_reg_xfer(d->regs, sizeof(d->regs), msgs, num_msgs, NULL, d);
}

static int tps65132_emul_init(const struct emul *target, const struct device *parent)
{
	ARG_UNUSED(parent);
	tps65132_emul_reset(target->data);
	return 0;
}

static const struct i2c_emul_api tps65132_emul_api = {
	.transfer = tps65132_emul_xfer,
};

/* Instantiate Zephyr emulators for every enabled DT node */
#if DT_HAS_COMPAT_STATUS_OKAY(bosch_bma580)
#define DT_DRV_COMPAT bosch_bma580
static struct bma580_emul_data bma580_emul_data_0;
EMUL_DT_INST_DEFINE(0, bma580_emul_init, &bma580_emul_data_0, NULL,
		    &bma580_emul_api, NULL);
#undef DT_DRV_COMPAT
#endif

#if DT_HAS_COMPAT_STATUS_OKAY(qst_qmc6308)
#define DT_DRV_COMPAT qst_qmc6308
static struct qmc6308_emul_data qmc6308_emul_data_0;
EMUL_DT_INST_DEFINE(0, qmc6308_emul_init, &qmc6308_emul_data_0, NULL,
		    &qmc6308_emul_api, NULL);
#undef DT_DRV_COMPAT
#endif

#if DT_HAS_COMPAT_STATUS_OKAY(pixart_pag7982)
#define DT_DRV_COMPAT pixart_pag7982
static struct pag7982_emul_data pag7982_emul_data_0;
EMUL_DT_INST_DEFINE(0, pag7982_emul_init, &pag7982_emul_data_0, NULL,
		    &pag7982_emul_api, NULL);
#undef DT_DRV_COMPAT
#endif

#if DT_HAS_COMPAT_STATUS_OKAY(ti_tps65132)
#define DT_DRV_COMPAT ti_tps65132
static struct tps65132_emul_data tps65132_emul_data_0;
EMUL_DT_INST_DEFINE(0, tps65132_emul_init, &tps65132_emul_data_0, NULL,
		    &tps65132_emul_api, NULL);
#undef DT_DRV_COMPAT
#endif
