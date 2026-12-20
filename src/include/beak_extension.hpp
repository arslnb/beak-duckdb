#pragma once
#include "duckdb.hpp"
#if __has_include("duckdb/main/extension/extension_loader.hpp")
#include "duckdb/main/extension/extension_loader.hpp"
#define BEAK_EXTENSION_LOADER
#endif

namespace duckdb {
class BeakExtension : public Extension {
public:
#ifdef BEAK_EXTENSION_LOADER
    void Load(ExtensionLoader &loader) override;
#else
    void Load(DuckDB &db) override;
#endif
    std::string Name() override;
    std::string Version() const override;
};
} // namespace duckdb
