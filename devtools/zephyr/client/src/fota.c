/*
 * Copyright (c) 2026 Jonas Remmert
 *
 * SPDX-License-Identifier: Apache-2.0
 */

#include <errno.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>

#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/logging/log_ctrl.h>
#if defined(CONFIG_BOOTLOADER_MCUBOOT)
#include <zephyr/dfu/flash_img.h>
#include <zephyr/dfu/mcuboot.h>
#include <zephyr/storage/flash_map.h>
#include <zephyr/sys/reboot.h>
#endif
#include <zephyr/net/http/client.h>
#include <zephyr/net/lwm2m.h>
#include <zephyr/net/socket.h>
#if defined(CONFIG_LWM2M_APP_TEST_PKI)
#include <zephyr/net/tls_credentials.h>
#endif

#include "app.h"

LOG_MODULE_REGISTER(app_fota, LOG_LEVEL_INF);

#define FOTA_URI_MAX_LEN 256
#define FOTA_VER_MAX_LEN 64
#define FOTA_HTTP_BUF_LEN 1024
#define FOTA_PAYLOAD_MAX_LEN 4096

struct download_ctx {
#if defined(CONFIG_BOOTLOADER_MCUBOOT)
	struct flash_img_context flash_ctx;
	int flash_err;
	bool flash_closed;
#else
	uint8_t payload[FOTA_PAYLOAD_MAX_LEN];
	char staged_version[FOTA_VER_MAX_LEN];
	bool staged_rollback;
#endif
	size_t payload_len;
	int http_status;
	bool completed;
	bool truncated;
};

struct fota_ctx {
	bool auto_mode;
	char pending_uri[FOTA_URI_MAX_LEN];
	char work_uri[FOTA_URI_MAX_LEN];
	uint8_t recv_buf[FOTA_HTTP_BUF_LEN];
	struct download_ctx dl;
};

static K_MUTEX_DEFINE(uri_mutex);
static struct fota_ctx fota = {
	.auto_mode = IS_ENABLED(CONFIG_LWM2M_APP_FOTA_AUTO),
};

static int report(bool with_result)
{
	struct lwm2m_ctx *ctx = lwm2m_rd_client_ctx();
	const struct lwm2m_obj_path paths[] = {
		LWM2M_OBJ(LWM2M_OBJECT_FIRMWARE_ID, 0, 3),
		LWM2M_OBJ(LWM2M_OBJECT_FIRMWARE_ID, 0, 5),
	};

	if (!IS_ENABLED(CONFIG_FLOWNEXUS_FOTA_SEND_REPORT)) {
		return 0;
	}
	if (ctx == NULL) {
		return -ENOTCONN;
	}

	return lwm2m_send_cb(ctx, paths, with_result ? 2 : 1, NULL);
}

int fota_set_state(uint8_t state)
{
	int ret = lwm2m_set_u8(&LWM2M_OBJ(LWM2M_OBJECT_FIRMWARE_ID, 0, 3), state);

	return ret < 0 ? ret : report(false);
}

int fota_set_result(uint8_t result)
{
	return fota_report_state_result(STATE_IDLE, result);
}

int fota_report_state_result(uint8_t state, uint8_t result)
{
	int ret;

	/* Keep both resources in one notification */
	lwm2m_registry_lock();
	ret = lwm2m_set_u8(&LWM2M_OBJ(LWM2M_OBJECT_FIRMWARE_ID, 0, 3), state);
	if (ret == 0) {
		ret = lwm2m_set_u8(&LWM2M_OBJ(LWM2M_OBJECT_FIRMWARE_ID, 0, 5), result);
	}
	lwm2m_registry_unlock();
	return ret < 0 ? ret : report(true);
}

static void confirmed_work_handler(struct k_work *work)
{
	int ret;

	ARG_UNUSED(work);

	ret = fota_report_state_result(STATE_IDLE, RESULT_SUCCESS);
	if (ret < 0) {
		LOG_WRN("Failed to report FOTA confirmation (%d)", ret);
	}
}

static K_WORK_DEFINE(confirmed_work, confirmed_work_handler);

void fota_report_confirmed(void)
{
	k_work_submit(&confirmed_work);
}

void fota_set_auto_mode(bool enabled)
{
	fota.auto_mode = enabled;
	LOG_INF("fota mode=%s", enabled ? "auto" : "manual");
}

static int parse_http_uri(const char *uri, char *host, size_t host_len,
			  uint16_t *port, const char **path, bool *tls)
{
	const char *p;
	const char *slash;
	const char *colon;
	size_t hlen;

	if (!IS_ENABLED(CONFIG_LWM2M_APP_TEST_PKI) && strncmp(uri, "http://", 7) == 0) {
		*tls = false;
		p = uri + 7;
	} else if (IS_ENABLED(CONFIG_LWM2M_APP_TEST_PKI) && strncmp(uri, "https://", 8) == 0) {
		*tls = true;
		p = uri + 8;
	} else {
		return -EINVAL;
	}
	slash = strchr(p, '/');
	if (slash == NULL) {
		*path = "/";
		slash = p + strlen(p);
	} else {
		*path = slash;
	}

	colon = memchr(p, ':', slash - p);
	if (colon != NULL) {
		char *end;
		unsigned long parsed = strtoul(colon + 1, &end, 10);

		if (end != slash || parsed == 0 || parsed > 65535) {
			return -EINVAL;
		}
		*port = (uint16_t)parsed;
		hlen = colon - p;
	} else {
		*port = *tls ? 443 : 80;
		hlen = slash - p;
	}

	if (hlen == 0 || hlen >= host_len) {
		return -EINVAL;
	}
	memcpy(host, p, hlen);
	host[hlen] = '\0';
	return 0;
}

static int http_response_cb(struct http_response *rsp, enum http_final_call final_data,
			    void *user_data)
{
	struct download_ctx *ctx = user_data;

	ctx->http_status = rsp->http_status_code;
#if defined(CONFIG_BOOTLOADER_MCUBOOT)
	if (ctx->http_status == 200 && ctx->flash_err == 0 &&
	    (rsp->body_frag_len > 0 || final_data == HTTP_DATA_FINAL)) {
		bool flush = (final_data == HTTP_DATA_FINAL);

		ctx->flash_err = flash_img_buffered_write(&ctx->flash_ctx, rsp->body_frag_start,
							  rsp->body_frag_len, flush);
		if (flush) {
			ctx->flash_closed = true;
		}
		if (ctx->flash_err == 0) {
			ctx->payload_len += rsp->body_frag_len;
		}
	}
#else
	if (rsp->body_frag_len > 0) {
		size_t space = sizeof(ctx->payload) - ctx->payload_len;
		size_t to_copy = rsp->body_frag_len < space ? rsp->body_frag_len : space;

		if (to_copy > 0) {
			memcpy(ctx->payload + ctx->payload_len, rsp->body_frag_start, to_copy);
			ctx->payload_len += to_copy;
		}
		if (to_copy < rsp->body_frag_len) {
			ctx->truncated = true;
		}
	}
#endif
	if (final_data == HTTP_DATA_FINAL) {
		ctx->completed = true;
	}
	return 0;
}

static int open_socket(const char *host, bool tls)
{
	int sock = zsock_socket(AF_INET, SOCK_STREAM, tls ? IPPROTO_TLS_1_2 : IPPROTO_TCP);

	if (sock < 0 || !tls) {
		return sock;
	}
#if defined(CONFIG_LWM2M_APP_TEST_PKI)
	sec_tag_t tags[] = {CONFIG_LWM2M_APP_FOTA_TLS_TAG};
	int verify = ZSOCK_TLS_PEER_VERIFY_REQUIRED;

	if (zsock_setsockopt(sock, ZSOCK_SOL_TLS, ZSOCK_TLS_SEC_TAG_LIST, tags, sizeof(tags)) < 0 ||
	    zsock_setsockopt(sock, ZSOCK_SOL_TLS, ZSOCK_TLS_HOSTNAME, host, strlen(host) + 1) < 0 ||
	    zsock_setsockopt(sock, ZSOCK_SOL_TLS, ZSOCK_TLS_PEER_VERIFY, &verify,
			     sizeof(verify)) < 0) {
		int err = errno;

		zsock_close(sock);
		errno = err;
		return -1;
	}
#endif
	return sock;
}

static int download_http_binary(struct download_ctx *ctx, uint8_t *recv_buf, size_t recv_buf_len,
				const char *host, uint16_t port, const char *path, bool tls)
{
	struct sockaddr_in addr;
	struct http_request req;
	int sock;
	int ret;

	memset(ctx, 0, sizeof(*ctx));
#if defined(CONFIG_BOOTLOADER_MCUBOOT)
	ret = flash_img_init(&ctx->flash_ctx);
	if (ret < 0) {
		LOG_ERR("flash_img_init failed (%d)", ret);
		return ret;
	}
#endif
	memset(&addr, 0, sizeof(addr));
	addr.sin_family = AF_INET;
	addr.sin_port = htons(port);
	if (zsock_inet_pton(AF_INET, host, &addr.sin_addr) != 1) {
		struct zsock_addrinfo hints = {.ai_family = AF_INET, .ai_socktype = SOCK_STREAM};
		struct zsock_addrinfo *res = NULL;

		if (zsock_getaddrinfo(host, NULL, &hints, &res) != 0 || res == NULL) {
			LOG_ERR("Cannot resolve %s", host);
			ret = -EINVAL;
			goto out_close_flash;
		}
		addr.sin_addr = ((struct sockaddr_in *)res->ai_addr)->sin_addr;
		zsock_freeaddrinfo(res);
	}

	sock = open_socket(host, tls);
	if (sock < 0) {
		ret = -errno;
		goto out_close_flash;
	}

	ret = zsock_connect(sock, (struct sockaddr *)&addr, sizeof(addr));
	if (ret < 0) {
		ret = -errno;
		zsock_close(sock);
		goto out_close_flash;
	}

	memset(&req, 0, sizeof(req));
	req.method = HTTP_GET;
	req.url = path;
	req.host = host;
	req.protocol = "HTTP/1.1";
	req.response = http_response_cb;
	req.recv_buf = recv_buf;
	req.recv_buf_len = recv_buf_len;

	ret = http_client_req(sock, &req, 30000, ctx);
	zsock_close(sock);

out_close_flash:
#if defined(CONFIG_BOOTLOADER_MCUBOOT)
	if (!ctx->flash_closed && ctx->flash_ctx.flash_area != NULL) {
		flash_area_close(ctx->flash_ctx.flash_area);
		ctx->flash_ctx.flash_area = NULL;
		ctx->flash_closed = true;
	}
#endif
	return ret;
}

#if defined(CONFIG_BOOTLOADER_MCUBOOT)
static int fota_finalize_download(struct download_ctx *ctx)
{
	if (ctx->flash_err < 0 || ctx->payload_len == 0) {
		LOG_ERR("FOTA flash write failed (err=%d len=%zu)", ctx->flash_err,
			ctx->payload_len);
		fota_report_state_result(STATE_IDLE, RESULT_NO_STORAGE);
		return -EIO;
	}
	LOG_INF("FOTA image written to slot1 (%zu bytes)", ctx->payload_len);
	return 0;
}

static void fota_apply_update(const struct download_ctx *ctx)
{
	int ret;

	ARG_UNUSED(ctx);

	ret = boot_request_upgrade(BOOT_UPGRADE_TEST);
	if (ret < 0) {
		LOG_ERR("boot_request_upgrade failed (%d)", ret);
		fota_report_state_result(STATE_IDLE, RESULT_INTEGRITY_FAILED);
		return;
	}
	LOG_INF("MCUboot upgrade requested; rebooting");
	k_msleep(200);
	LOG_PANIC();
	sys_reboot(SYS_REBOOT_COLD);
}
#else
static void inspect_downloaded_payload(struct download_ctx *ctx)
{
	ctx->staged_version[0] = '\0';
	ctx->staged_rollback = false;

	if (ctx->payload_len >= 11 && memcmp(ctx->payload, "FW:ROLLBACK", 11) == 0) {
		ctx->staged_rollback = true;
		return;
	}
	if (ctx->payload_len > 3 && memcmp(ctx->payload, "FW:", 3) == 0) {
		size_t i = 3;
		size_t out = 0;

		while (i < ctx->payload_len && out < sizeof(ctx->staged_version) - 1 &&
		       ctx->payload[i] != '\n' && ctx->payload[i] != '\r') {
			ctx->staged_version[out++] = (char)ctx->payload[i++];
		}
		ctx->staged_version[out] = '\0';
	}
}

static int fota_finalize_download(struct download_ctx *ctx)
{
	if (ctx->truncated) {
		LOG_ERR("FOTA payload exceeded buffer (%zu bytes)", sizeof(ctx->payload));
		fota_report_state_result(STATE_IDLE, RESULT_OUT_OF_MEM);
		return -ENOMEM;
	}
	if (ctx->payload_len == 0 ||
	    (ctx->payload_len >= 7 && memcmp(ctx->payload, "CORRUPT", 7) == 0)) {
		LOG_ERR("FOTA integrity check failed (len=%zu)", ctx->payload_len);
		fota_report_state_result(STATE_IDLE, RESULT_INTEGRITY_FAILED);
		return -EINVAL;
	}

	inspect_downloaded_payload(ctx);
	LOG_INF("FOTA download complete (%zu bytes, staged=%s, rollback=%d)",
		ctx->payload_len, ctx->staged_version, ctx->staged_rollback);
	return 0;
}

static void fota_apply_update(const struct download_ctx *ctx)
{
	if (ctx->staged_rollback) {
		LOG_WRN("Simulated rollback triggered; reporting RESULT_UPDATE_FAILED");
		fota_report_state_result(STATE_IDLE, RESULT_UPDATE_FAILED);
		return;
	}

	if (ctx->staged_version[0] != '\0') {
		int ret = lwm2m_set_string(&LWM2M_OBJ(LWM2M_OBJECT_DEVICE_ID, 0, 3),
					   ctx->staged_version);

		if (ret < 0) {
			LOG_ERR("Failed to update firmware version (%d)", ret);
		}
	}
	LOG_INF("Simulated apply complete (version=%s); reporting RESULT_SUCCESS",
		ctx->staged_version);
	fota_report_state_result(STATE_IDLE, RESULT_SUCCESS);
}
#endif

static void download_work_handler(struct k_work *work)
{
	char host[128];
	uint16_t port = 0;
	const char *path = NULL;
	bool tls = false;
	int ret;

	ARG_UNUSED(work);

	k_mutex_lock(&uri_mutex, K_FOREVER);
	memcpy(fota.work_uri, fota.pending_uri, sizeof(fota.work_uri));
	k_mutex_unlock(&uri_mutex);

	if (parse_http_uri(fota.work_uri, host, sizeof(host), &port, &path, &tls) < 0) {
		LOG_ERR("Invalid FOTA URI: %s", fota.work_uri);
		fota_report_state_result(STATE_IDLE, RESULT_INVALID_URI);
		return;
	}

	/* Report DOWNLOADING + RESULT_DEFAULT together (real LwM2M behavior). */
	fota_report_state_result(STATE_DOWNLOADING, RESULT_DEFAULT);

	ret = download_http_binary(&fota.dl, fota.recv_buf, sizeof(fota.recv_buf), host, port,
				   path, tls);
	if (ret < 0 || !fota.dl.completed) {
		LOG_ERR("FOTA HTTP download failed (ret=%d completed=%d)", ret, fota.dl.completed);
		fota_report_state_result(STATE_IDLE, RESULT_CONNECTION_LOST);
		return;
	}
	if (fota.dl.http_status != 200) {
		LOG_ERR("FOTA HTTP status %d", fota.dl.http_status);
		fota_report_state_result(STATE_IDLE, RESULT_UPDATE_FAILED);
		return;
	}
	if (fota_finalize_download(&fota.dl) == 0) {
		fota_set_state(STATE_DOWNLOADED);
	}
}

static K_WORK_DEFINE(download_work, download_work_handler);

static void report_updating(struct k_work *work)
{
	int ret;

	ARG_UNUSED(work);

	ret = report(false);
	if (ret < 0) {
		if (!fota.auto_mode) {
			LOG_ERR("Cannot report update state (%d)", ret);
			return;
		}
		LOG_WRN("Cannot report update state (%d); continuing apply in auto mode", ret);
	}

	if (!fota.auto_mode) {
		return;
	}

	fota_apply_update(&fota.dl);
}

static K_WORK_DEFINE(updating_work, report_updating);

static int package_uri_cb(uint16_t obj_inst_id, uint16_t res_id, uint16_t res_inst_id,
			  uint8_t *data, uint16_t data_len, bool last_block, size_t total_size,
			  size_t offset)
{
	LOG_INF("write 5/0/1=%.*s", data_len, (char *)data);
	if (data_len == 0) {
		return 0;
	}
	/* Clear any previous RESULT_SUCCESS before starting a new update. */
	(void)lwm2m_set_u8(&LWM2M_OBJ(LWM2M_OBJECT_FIRMWARE_ID, 0, 5), RESULT_DEFAULT);
	if (!fota.auto_mode) {
		return 0;
	}
	if (data_len >= sizeof(fota.pending_uri)) {
		LOG_ERR("FOTA URI too long (%u bytes)", data_len);
		fota_report_state_result(STATE_IDLE, RESULT_INVALID_URI);
		return 0;
	}
	k_mutex_lock(&uri_mutex, K_FOREVER);
	memcpy(fota.pending_uri, data, data_len);
	fota.pending_uri[data_len] = '\0';
	k_mutex_unlock(&uri_mutex);
	k_work_submit(&download_work);
	return 0;
}

static int update_cb(uint16_t obj_inst_id, uint8_t *args, uint16_t args_len)
{
	LOG_INF("execute 5/0/2 (update)");
	k_work_submit(&updating_work);
	return 0;
}

int fota_obj_init(void)
{
	lwm2m_firmware_set_update_cb(update_cb);
	return lwm2m_register_post_write_callback(&LWM2M_OBJ(LWM2M_OBJECT_FIRMWARE_ID, 0, 1),
						  package_uri_cb);
}
