# Copyright (c) 2026 Jonas Remmert
# SPDX-License-Identifier: Apache-2.0

if(BOARD STREQUAL "nucleo_h753zi")
  set(mcuboot_DTC_OVERLAY_FILE ${APP_DIR}/boards/nucleo_h753zi_mcuboot.overlay CACHE INTERNAL "")
endif()
