/* SPDX-License-Identifier: Apache-2.0 */
#include "duvi_hal.h"
#include "duvi_proto.h"

#include <zephyr/kernel.h>
#include <zephyr/sys/printk.h>
#include <version.h>

int main(void)
{
	printk("Duvi Eyewear OS (Zephyr %s, board=%s)\n",
	       KERNEL_VERSION_STRING, CONFIG_BOARD);

	duvi_hal_init();
	duvi_proto_init();
	duvi_hal_run_sim();

	while (1) {
		k_sleep(K_FOREVER);
	}
	return 0;
}
