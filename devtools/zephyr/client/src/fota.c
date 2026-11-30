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
#include <zephyr/net/http/client.h>
#include <zephyr/net/lwm2m.h>
#include <zephyr/net/socket.h>

#include "app.h"

LOG_MODULE_REGISTER(app_fota, LOG_LEVEL_INF);

#define FOTA_URI_MAX_LEN 256
#define FOTA_VER_MAX_LEN 64
#define FOTA_HTTP_BUF_LEN 1024
#define FOTA_PAYLOAD_MAX_LEN 4096

static bool auto_mode;
static char pending_uri[FOTA_URI_MAX_LEN];
static char staged_version[FOTA_VER_MAX_LEN];
static bool staged_rollback;

struct download_ctx {
	uint8_t payload[FOTA_PAYLOAD_MAX_LEN];
	size_t payload_len;
	int http_status;
	bool completed;
	bool truncated;
};

static struct download_ctx dl_ctx;

static int report(bool with_result)
{
	struct lwm2m_ctx *ctx = lwm2m_rd_client_ctx();
	const struct lwm2m_obj_path paths[] = {
		LWM2M_OBJ(LWM2M_OBJECT_FIRMWARE_ID, 0, 3),
		LWM2M_OBJ(LWM2M_OBJECT_FIRMWARE_ID, 0, 5),
	};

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
	int ret = lwm2m_set_u8(&LWM2M_OBJ(LWM2M_OBJECT_FIRMWARE_ID, 0, 3), state);

	if (ret == 0) {
		ret = lwm2m_set_u8(&LWM2M_OBJ(LWM2M_OBJECT_FIRMWARE_ID, 0, 5), result);
	}
	return ret < 0 ? ret : report(true);
}

void fota_set_auto_mode(bool enabled)
{
	auto_mode = enabled;
	LOG_INF("fota mode=%s", enabled ? "auto" : "manual");
}

static int parse_http_uri(const char *uri, char *host, size_t host_len,
			  uint16_t *port, const char **path)
{
	const char *p;
	const char *slash;
	const char *colon;
	size_t hlen;

	if (strncmp(uri, "http://", 7) != 0) {
		return -EINVAL;
	}
	p = uri + 7;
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
		*port = 80;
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
	if (final_data == HTTP_DATA_FINAL) {
		ctx->completed = true;
	}
	return 0;
}

static int download_http_binary(const char *host, uint16_t port, const char *path)
{
	static uint8_t recv_buf[FOTA_HTTP_BUF_LEN];
	struct sockaddr_in addr;
	struct http_request req;
	int sock;
	int ret;

	memset(&dl_ctx, 0, sizeof(dl_ctx));
	memset(&addr, 0, sizeof(addr));
	addr.sin_family = AF_INET;
	addr.sin_port = htons(port);
	if (zsock_inet_pton(AF_INET, host, &addr.sin_addr) != 1) {
		return -EINVAL;
	}

	sock = zsock_socket(AF_INET, SOCK_STREAM, IPPROTO_TCP);
	if (sock < 0) {
		return -errno;
	}

	ret = zsock_connect(sock, (struct sockaddr *)&addr, sizeof(addr));
	if (ret < 0) {
		ret = -errno;
		zsock_close(sock);
		return ret;
	}

	memset(&req, 0, sizeof(req));
	req.method = HTTP_GET;
	req.url = path;
	req.host = host;
	req.protocol = "HTTP/1.1";
	req.response = http_response_cb;
	req.recv_buf = recv_buf;
	req.recv_buf_len = sizeof(recv_buf);

	ret = http_client_req(sock, &req, 5000, &dl_ctx);
	zsock_close(sock);
	return ret;
}

static void inspect_downloaded_payload(void)
{
	staged_version[0] = '\0';
	staged_rollback = false;

	if (dl_ctx.payload_len >= 11 && memcmp(dl_ctx.payload, "FW:ROLLBACK", 11) == 0) {
		staged_rollback = true;
		return;
	}
	if (dl_ctx.payload_len > 3 && memcmp(dl_ctx.payload, "FW:", 3) == 0) {
		size_t i = 3;
		size_t out = 0;

		while (i < dl_ctx.payload_len && out < sizeof(staged_version) - 1 &&
		       dl_ctx.payload[i] != '\n' && dl_ctx.payload[i] != '\r') {
			staged_version[out++] = (char)dl_ctx.payload[i++];
		}
		staged_version[out] = '\0';
	}
}

static void download_work_handler(struct k_work *work)
{
	char host[128];
	uint16_t port = 0;
	const char *path = NULL;
	int ret;

	ARG_UNUSED(work);

	if (parse_http_uri(pending_uri, host, sizeof(host), &port, &path) < 0) {
		LOG_ERR("Invalid FOTA URI: %s", pending_uri);
		fota_report_state_result(STATE_IDLE, RESULT_INVALID_URI);
		return;
	}

	/* Report DOWNLOADING + RESULT_DEFAULT together (real LwM2M behavior). */
	fota_report_state_result(STATE_DOWNLOADING, RESULT_DEFAULT);

	ret = download_http_binary(host, port, path);
	if (ret < 0 || !dl_ctx.completed) {
		LOG_ERR("FOTA HTTP download failed (ret=%d completed=%d)", ret, dl_ctx.completed);
		fota_report_state_result(STATE_IDLE, RESULT_CONNECTION_LOST);
		return;
	}
	if (dl_ctx.http_status != 200) {
		LOG_ERR("FOTA HTTP status %d", dl_ctx.http_status);
		fota_report_state_result(STATE_IDLE, RESULT_UPDATE_FAILED);
		return;
	}
	if (dl_ctx.truncated) {
		LOG_ERR("FOTA payload exceeded buffer (%zu bytes)", sizeof(dl_ctx.payload));
		fota_report_state_result(STATE_IDLE, RESULT_OUT_OF_MEM);
		return;
	}
	if (dl_ctx.payload_len == 0 ||
	    (dl_ctx.payload_len >= 7 && memcmp(dl_ctx.payload, "CORRUPT", 7) == 0)) {
		LOG_ERR("FOTA integrity check failed (len=%zu)", dl_ctx.payload_len);
		fota_report_state_result(STATE_IDLE, RESULT_INTEGRITY_FAILED);
		return;
	}

	inspect_downloaded_payload();
	LOG_INF("FOTA download complete (%zu bytes, staged=%s, rollback=%d)",
		dl_ctx.payload_len, staged_version, staged_rollback);
	fota_set_state(STATE_DOWNLOADED);
}

static K_WORK_DEFINE(download_work, download_work_handler);

static void report_updating(struct k_work *work)
{
	int ret;

	ARG_UNUSED(work);

	ret = report(false);
	if (ret < 0) {
		LOG_ERR("Cannot report update state (%d)", ret);
		return;
	}

	if (!auto_mode) {
		return;
	}

	if (staged_rollback) {
		LOG_WRN("Simulated rollback triggered; reporting RESULT_UPDATE_FAILED");
		fota_report_state_result(STATE_IDLE, RESULT_UPDATE_FAILED);
		return;
	}

	if (staged_version[0] != '\0') {
		lwm2m_set_string(&LWM2M_OBJ(LWM2M_OBJECT_DEVICE_ID, 0, 3), staged_version);
	}
	LOG_INF("Simulated apply complete (version=%s); reporting RESULT_SUCCESS", staged_version);
	fota_report_state_result(STATE_IDLE, RESULT_SUCCESS);
}

static K_WORK_DEFINE(updating_work, report_updating);

static int package_uri_cb(uint16_t obj_inst_id, uint16_t res_id, uint16_t res_inst_id,
			  uint8_t *data, uint16_t data_len, bool last_block, size_t total_size,
			  size_t offset)
{
	LOG_INF("write 5/0/1=%.*s", data_len, (char *)data);
	if (auto_mode && data_len > 0 && data_len < sizeof(pending_uri)) {
		memcpy(pending_uri, data, data_len);
		pending_uri[data_len] = '\0';
		k_work_submit(&download_work);
	}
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
