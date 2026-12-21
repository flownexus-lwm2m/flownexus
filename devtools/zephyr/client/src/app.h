/*
 * Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#ifndef FLOWNEXUS_APP_H_
#define FLOWNEXUS_APP_H_

#include <stdbool.h>
#include <stdint.h>

struct lwm2m_ctx;

int device_obj_init(void);
int sensors_obj_init(void);
int fota_obj_init(void);
int fota_set_state(uint8_t state);
int fota_set_result(uint8_t result);
int fota_report_state_result(uint8_t state, uint8_t result);
void fota_report_confirmed(void);
void fota_set_auto_mode(bool enabled);
int app_lwm2m_start(const char *endpoint, uint32_t rng_skip);
int app_credentials_init(struct lwm2m_ctx *ctx);

#endif /* FLOWNEXUS_APP_H_ */
