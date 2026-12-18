# SPDX-License-Identifier: Apache-2.0
cmake_minimum_required(VERSION 3.20.0)

if(SYSBUILD)
    set(EXTRA_CONF_FILE "prj_sysbuild.conf" CACHE STRING "Extra config file" FORCE)
endif()

find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(duvi_eyewear_os)

target_sources(app PRIVATE
    src/main.c
    src/duvi_proto.c
    src/wake_word.cc
)

if(CONFIG_HALO_BOARD)
    target_sources(app PRIVATE src/hal_halo.c)
    target_include_directories(app PRIVATE ../../drivers/audio/max98357a/include)
else()
    target_sources(app PRIVATE
        src/hal_sim.c
        src/halo_hw_emul.c
        ../../drivers/audio/max98357a/speaker_protect.c
    )
    target_include_directories(app PRIVATE ../../drivers/audio/max98357a)
endif()
