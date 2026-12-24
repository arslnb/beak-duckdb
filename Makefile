PROJ_DIR := $(dir $(abspath $(lastword $(MAKEFILE_LIST))))
EXT_NAME := beak
EXT_CONFIG := $(PROJ_DIR)extension_config.cmake

# DuckDB Community Extensions checks out the shared build rules alongside Beak.
include extension-ci-tools/makefiles/duckdb_extension.Makefile
