/*
 * Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

/* Test-only device credentials of devtools/test-pki, never for production. */

#include <string.h>

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/net/lwm2m.h>
#include <zephyr/net/tls_credentials.h>

#include <zephyr/arch/posix/posix_trace.h>

#include "cmdline.h"
#include "posix_native_task.h"

#include "app.h"

LOG_MODULE_REGISTER(app_credentials, LOG_LEVEL_INF);

static const unsigned char e2e_dtls_1_device_chain_pem[] = {
#include "test_pki/e2e_dtls_1_device_chain_pem.inc"
	0x00};
static const unsigned char e2e_dtls_1_device_key[] = {
#include "test_pki/e2e_dtls_1_device_key.inc"
	0x00};
static const unsigned char e2e_dtls_1_ca_root_pem[] = {
#include "test_pki/e2e_dtls_1_ca_root_pem.inc"
	0x00};

static const unsigned char e2e_dtls_2_device_chain_pem[] = {
#include "test_pki/e2e_dtls_2_device_chain_pem.inc"
	0x00};
static const unsigned char e2e_dtls_2_device_key[] = {
#include "test_pki/e2e_dtls_2_device_key.inc"
	0x00};
static const unsigned char e2e_dtls_2_ca_root_pem[] = {
#include "test_pki/e2e_dtls_2_ca_root_pem.inc"
	0x00};

static const unsigned char no_client_auth_device_chain_pem[] = {
#include "test_pki/no_client_auth_device_chain_pem.inc"
	0x00};
static const unsigned char no_client_auth_device_key[] = {
#include "test_pki/no_client_auth_device_key.inc"
	0x00};
static const unsigned char no_client_auth_ca_root_pem[] = {
#include "test_pki/no_client_auth_ca_root_pem.inc"
	0x00};

static const unsigned char untrusted_ca_device_chain_pem[] = {
#include "test_pki/untrusted_ca_device_chain_pem.inc"
	0x00};
static const unsigned char untrusted_ca_device_key[] = {
#include "test_pki/untrusted_ca_device_key.inc"
	0x00};
static const unsigned char untrusted_ca_ca_root_pem[] = {
#include "test_pki/untrusted_ca_ca_root_pem.inc"
	0x00};

static const unsigned char untrusted_server_device_chain_pem[] = {
#include "test_pki/untrusted_server_device_chain_pem.inc"
	0x00};
static const unsigned char untrusted_server_device_key[] = {
#include "test_pki/untrusted_server_device_key.inc"
	0x00};
static const unsigned char untrusted_server_ca_root_pem[] = {
#include "test_pki/untrusted_server_ca_root_pem.inc"
	0x00};

struct cred_set {
	const char *name;
	const unsigned char *chain;
	size_t chain_len;
	const unsigned char *key;
	size_t key_len;
	const unsigned char *ca;
	size_t ca_len;
};

#define CRED_SET(n, sym)                                                                           \
	{                                                                                          \
		.name = n, .chain = sym##_device_chain_pem,                                        \
		.chain_len = sizeof(sym##_device_chain_pem), .key = sym##_device_key,              \
		.key_len = sizeof(sym##_device_key), .ca = sym##_ca_root_pem,                      \
		.ca_len = sizeof(sym##_ca_root_pem),                                               \
	}

static const struct cred_set cred_sets[] = {
	CRED_SET("e2e-dtls-1", e2e_dtls_1),
	CRED_SET("e2e-dtls-2", e2e_dtls_2),
	CRED_SET("no-client-auth", no_client_auth),
	CRED_SET("untrusted-ca", untrusted_ca),
	CRED_SET("untrusted-server", untrusted_server),
};

static char *pki_set_name;
static const struct cred_set *active_set;

static void add_pki_set_option(void)
{
	static struct args_struct_t pki_options[] = {
		{
			.option = "pki-set",
			.name = "name",
			.type = 's',
			.dest = (void *)&pki_set_name,
			.descript = "Test PKI device credential set: e2e-dtls-1, e2e-dtls-2, "
				    "no-client-auth, untrusted-ca, or untrusted-server",
		},
		ARG_TABLE_ENDMARKER,
	};

	native_add_command_line_opts(pki_options);
}

NATIVE_TASK(add_pki_set_option, PRE_BOOT_1, 10);

static int add_credentials(sec_tag_t tag)
{
	const struct cred_set *set = active_set;
	int ret;

	(void)tls_credential_delete(tag, TLS_CREDENTIAL_CA_CERTIFICATE);
	(void)tls_credential_delete(tag, TLS_CREDENTIAL_PUBLIC_CERTIFICATE);
	(void)tls_credential_delete(tag, TLS_CREDENTIAL_PRIVATE_KEY);

	ret = tls_credential_add(tag, TLS_CREDENTIAL_CA_CERTIFICATE, set->ca, set->ca_len);
	if (ret == 0) {
		ret = tls_credential_add(tag, TLS_CREDENTIAL_PUBLIC_CERTIFICATE, set->chain,
					 set->chain_len);
	}
	if (ret == 0) {
		ret = tls_credential_add(tag, TLS_CREDENTIAL_PRIVATE_KEY, set->key, set->key_len);
	}
	if (ret < 0) {
		LOG_ERR("Failed to add TLS credentials to tag %d (%d)", tag, ret);
	}
	return ret;
}

static int load_lwm2m_credentials(struct lwm2m_ctx *ctx)
{
	return add_credentials(ctx->tls_tag);
}

int app_credentials_init(struct lwm2m_ctx *ctx)
{
	/* native_sim resets option variables to NULL when the option is absent */
	if (pki_set_name == NULL) {
		pki_set_name = "e2e-dtls-1";
	}
	for (size_t i = 0; i < ARRAY_SIZE(cred_sets); i++) {
		if (strcmp(cred_sets[i].name, pki_set_name) == 0) {
			active_set = &cred_sets[i];
		}
	}
	if (active_set == NULL) {
		posix_print_error_and_exit("Unknown test PKI set %s\n", pki_set_name);
	}
	LOG_INF("Test PKI set %s", active_set->name);
	ctx->tls_tag = CONFIG_LWM2M_APP_TLS_TAG;
	ctx->load_credentials = load_lwm2m_credentials;
	return add_credentials(CONFIG_LWM2M_APP_FOTA_TLS_TAG);
}
