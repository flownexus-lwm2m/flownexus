# SPDX-License-Identifier: Apache-2.0

cmake_minimum_required(VERSION 3.20.0)
find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(flownexus_client)

target_sources(app PRIVATE
	src/main.c
	src/device.c
	src/fota.c
	src/sensors.c
	src/shell.c
)

if(CONFIG_LWM2M_APP_TEST_PKI)
	set(test_pki ${CMAKE_CURRENT_SOURCE_DIR}/../../test-pki/devices)
	set(gen_dir ${ZEPHYR_BINARY_DIR}/include/generated/test_pki)
	foreach(set e2e-dtls-1 e2e-dtls-2 no-client-auth untrusted-ca untrusted-server)
		string(REPLACE "-" "_" sym ${set})
		foreach(kind device-chain.pem device.key ca-root.pem)
			string(REPLACE "-" "_" kind_sym ${kind})
			string(REPLACE "." "_" kind_sym ${kind_sym})
			generate_inc_file_for_target(app ${test_pki}/${set}/${kind}
				${gen_dir}/${sym}_${kind_sym}.inc)
		endforeach()
	endforeach()
	target_include_directories(app PRIVATE ${ZEPHYR_BINARY_DIR}/include/generated)
	target_sources(app PRIVATE src/credentials.c)
endif()
