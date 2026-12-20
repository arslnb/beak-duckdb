#define DUCKDB_EXTENSION_MAIN
#include "beak_extension.hpp"
#include "beak.hpp"

#include "duckdb/catalog/catalog.hpp"
#include "duckdb/catalog/catalog_entry/schema_catalog_entry.hpp"
#include "duckdb/catalog/catalog_entry/table_catalog_entry.hpp"
#include "duckdb/catalog/catalog_entry/view_catalog_entry.hpp"
#include "duckdb/catalog/catalog_search_path.hpp"
#include "duckdb/main/client_data.hpp"
#include "duckdb/main/config.hpp"
#include "duckdb/main/database_manager.hpp"
#include "duckdb/parser/constraints/foreign_key_constraint.hpp"
#include "duckdb/parser/constraints/unique_constraint.hpp"
#include "duckdb/parser/parser.hpp"
#include "duckdb/parser/tableref/subqueryref.hpp"
#ifndef BEAK_EXTENSION_LOADER
#include "duckdb/main/extension_util.hpp"
#endif
#if __has_include("duckdb/common/identifier.hpp")
#define BEAK_IDENTIFIERS
#endif
#if __has_include(<cjson/cJSON.h>)
#include <cjson/cJSON.h>
#else
#include <cJSON.h>
#endif
#include <algorithm>
#include <memory>

namespace duckdb {
namespace {
using Json = std::unique_ptr<cJSON, decltype(&cJSON_Delete)>;

std::string Serialize(cJSON *node) {
    std::unique_ptr<char, decltype(&cJSON_free)> text(cJSON_PrintUnformatted(node), cJSON_free);
    if (!text) {
        throw InvalidInputException("Cannot encode Beak metadata");
    }
    return text.get();
}

void AddMenu(cJSON *obj, const char *name, const beak::Menu &menu) {
    auto data = cJSON_AddObjectToObject(obj, name);
    for (const auto &pair : menu) {
        cJSON_AddStringToObject(data, pair.first.c_str(), pair.second.c_str());
    }
}

beak::Menu ParseChoices(const std::string &text) {
    if (text.size() > 16384 || text.find("\\u0000") != std::string::npos) {
        throw InvalidInputException("Invalid clarification JSON");
    }
    Json root(cJSON_ParseWithOpts(text.c_str(), nullptr, true), cJSON_Delete);
    if (!cJSON_IsObject(root.get())) {
        throw InvalidInputException("Supply clarifications as a JSON object");
    }
    beak::Menu choices;
    for (auto child = root->child; child; child = child->next) {
        if (!cJSON_IsString(child) || !choices.emplace(child->string, child->valuestring).second) {
            throw InvalidInputException("Use unique clarification keys with string values");
        }
    }
    return choices;
}

const string &Raw(const string &name) { return name; }
#ifdef BEAK_IDENTIFIERS
const string &Raw(const Identifier &name) { return name.GetIdentifierName(); }
#endif

// Never stringify nested type definitions or enum dictionaries in provider metadata.
string ColumnType(const LogicalType &type) {
    if (type.id() == LogicalTypeId::DECIMAL) {
        return type.ToString();
    }
    return LogicalTypeIdToString(type.id());
}

template <typename T>
void AddColumns(beak::Table &table, const T &names, const vector<LogicalType> &types) {
    if (names.size() != types.size()) {
        throw InvalidInputException("Inconsistent catalog column information");
    }
    for (size_t i = 0; i < names.size(); i++) {
        table.columns.push_back({Raw(names[i]), ColumnType(types[i])});
    }
}

// View metadata moved into ViewColumnInfo after DuckDB 1.4.
template <class View>
auto ReadView(beak::Table &table, View &view, int) -> decltype(view.GetColumnInfo(), void()) {
    auto info = view.GetColumnInfo();
    if (info) {
        AddColumns(table, info->names, info->types);
    }
}
template <class View>
void ReadView(beak::Table &table, View &view, long) {
    AddColumns(table, view.names, view.types);
}

struct Relation {
    beak::Table table;
    std::vector<beak::Link> links;
    bool temporary;
};

void ReadTable(Relation &rel, TableCatalogEntry &entry, const string &schema) {
    auto &columns = entry.GetColumns();
    AddColumns(rel.table, columns.GetColumnNames(), columns.GetColumnTypes());
    for (auto &constraint : entry.GetConstraints()) {
        if (constraint->type == ConstraintType::UNIQUE) {
            auto &unique = constraint->Cast<UniqueConstraint>();
            if (unique.is_primary_key) {
                for (size_t i = 0; i < rel.table.columns.size(); i++) {
                    auto &column = rel.table.columns[i];
                    column.primary = column.primary || unique.index.index == i ||
                        std::any_of(unique.columns.begin(), unique.columns.end(), [&](const auto &name) {
                            return StringUtil::CIEquals(Raw(name), column.name);
                        });
                }
            }
        } else if (constraint->type == ConstraintType::FOREIGN_KEY) {
            auto &fk = constraint->Cast<ForeignKeyConstraint>();
            if (fk.info.type != ForeignKeyType::FK_TYPE_FOREIGN_KEY_TABLE ||
                (!Raw(fk.info.schema).empty() && !StringUtil::CIEquals(Raw(fk.info.schema), schema)) ||
                fk.fk_columns.empty() || fk.fk_columns.size() != fk.pk_columns.size()) {
                continue;
            }
            beak::Link link{rel.table.name, Raw(fk.info.table), {}};
            for (size_t i = 0; i < fk.fk_columns.size(); ++i) {
                link.pairs.emplace_back(Raw(fk.fk_columns[i]), Raw(fk.pk_columns[i]));
            }
            rel.links.push_back(std::move(link));
        }
    }
}

beak::Schema Inspect(ClientContext &context) {
    // Catalog access uses the caller's transaction. A second connection would miss
    // temporary relations and uncommitted DDL. Do not scan data or execute views.
    std::map<string, Relation> visible;
    auto scan = [&](SchemaCatalogEntry &schema, bool temporary) {
        schema.Scan(context, CatalogType::TABLE_ENTRY, [&](CatalogEntry &entry) {
            if (entry.internal) {
                return;
            }
            Relation rel{{Raw(entry.name), {}}, {}, temporary};
            if (entry.type == CatalogType::TABLE_ENTRY) {
                ReadTable(rel, entry.Cast<TableCatalogEntry>(), Raw(schema.name));
            } else if (entry.type == CatalogType::VIEW_ENTRY) {
                ReadView(rel.table, entry.Cast<ViewCatalogEntry>(), 0);
            } else {
                return;
            }
            visible[StringUtil::Lower(Raw(entry.name))] = std::move(rel);
        });
    };
    auto &active = ClientData::Get(context).catalog_search_path->GetDefault();
#ifdef BEAK_IDENTIFIERS
    if (active.IsNested()) {
        throw InvalidInputException("Beak requires a single-level schema");
    }
    const auto &catalog = active.GetCatalog();
    const auto &schema = active.GetSchema();
#else
    const auto &catalog = active.catalog;
    const auto &schema = active.schema;
#endif
    // Without USE, the path's empty catalog can also resolve to temp.main.
    // Select the active database before applying normal temporary shadowing.
    const auto database = Raw(catalog).empty() ? DatabaseManager::GetDefaultDatabase(context) : catalog;
    scan(Catalog::GetSchema(context, database, schema), false);
    scan(Catalog::GetSchema(context, TEMP_CATALOG, DEFAULT_SCHEMA), true);
    beak::Schema result;
    for (auto &item : visible) {
        auto &rel = item.second;
        if (rel.table.columns.empty()) {
            continue;
        }
        result.tables.push_back(rel.table);
        for (auto &link : rel.links) {
            auto other = visible.find(StringUtil::Lower(link.right));
            if (other != visible.end() && !other->second.table.columns.empty() &&
                other->second.temporary == rel.temporary) {
                link.right = other->second.table.name;
                result.links.push_back(link);
            }
        }
    }
    return result;
}

string SchemaJson(const beak::Schema &schema) {
    Json obj(cJSON_CreateObject(), cJSON_Delete);
    auto tables = cJSON_AddArrayToObject(obj.get(), "tables");
    for (const auto &table : schema.tables) {
        auto node = cJSON_CreateObject();
        cJSON_AddItemToArray(tables, node);
        cJSON_AddStringToObject(node, "name", table.name.c_str());
        auto columns = cJSON_AddArrayToObject(node, "columns");
        for (const auto &column : table.columns) {
            auto c = cJSON_CreateObject();
            cJSON_AddItemToArray(columns, c);
            cJSON_AddStringToObject(c, "name", column.name.c_str());
            cJSON_AddStringToObject(c, "type", column.type.c_str());
            cJSON_AddBoolToObject(c, "primary", column.primary);
        }
    }
    auto links = cJSON_AddArrayToObject(obj.get(), "links");
    for (const auto &link : schema.links) {
        auto node = cJSON_CreateObject();
        cJSON_AddItemToArray(links, node);
        cJSON_AddStringToObject(node, "left", link.left.c_str());
        cJSON_AddStringToObject(node, "right", link.right.c_str());
        auto pairs = cJSON_AddArrayToObject(node, "pairs");
        for (const auto &pair : link.pairs) {
            const char *fields[] = {pair.first.c_str(), pair.second.c_str()};
            cJSON_AddItemToArray(pairs, cJSON_CreateStringArray(fields, 2));
        }
    }
    return Serialize(obj.get());
}

struct Outcome {
    string provider;
    beak::Plan plan;
    beak::Usage usage;
};

Json PlanJson(const Outcome &out) {
    Json obj(cJSON_CreateObject(), cJSON_Delete);
    cJSON_AddStringToObject(obj.get(), "provider", out.provider.c_str());
    auto &plan = out.plan;
    cJSON_AddStringToObject(obj.get(), "status", plan.status.c_str());
    if (!plan.message.empty()) {
        cJSON_AddStringToObject(obj.get(), "message", plan.message.c_str());
    }
    if (!plan.key.empty()) {
        cJSON_AddStringToObject(obj.get(), "key", plan.key.c_str());
        AddMenu(obj.get(), "options", plan.options);
    }
    if (plan.status == "ok") {
        cJSON_AddStringToObject(obj.get(), "sql", plan.sql.c_str());
    }
    AddMenu(obj.get(), "decisions", plan.decisions);
    auto usage = cJSON_AddObjectToObject(obj.get(), "usage");
    cJSON_AddStringToObject(usage, "model", out.usage.model.c_str());
    cJSON_AddNumberToObject(usage, "calls", static_cast<double>(out.usage.calls));
    cJSON_AddNumberToObject(usage, "input_tokens", static_cast<double>(out.usage.input_tokens));
    cJSON_AddNumberToObject(usage, "output_tokens", static_cast<double>(out.usage.output_tokens));
    return obj;
}

unique_ptr<SelectStatement> ReportStatement(const string &sql) {
#ifdef BEAK_IDENTIFIERS
    auto parser = Parser::GetBuiltinParser();
#else
    Parser parser;
#endif
    parser.ParseQuery(sql);
    if (sql.size() > 60000 || parser.statements.size() != 1 ||
        parser.statements[0]->type != StatementType::SELECT_STATEMENT) {
        throw InvalidInputException("Beak requires a single compiled SELECT");
    }
    return unique_ptr_cast<SQLStatement, SelectStatement>(std::move(parser.statements[0]));
}

string Ask(ClientContext &context, const vector<Value> &args, bool explain) {
    for (const auto &arg : args) {
        if (arg.IsNull() || arg.GetValue<string>().find('\0') != string::npos) {
            throw InvalidInputException("Use non-null Beak arguments without NUL characters");
        }
    }
    Value setting;
    if (!context.TryGetCurrentSetting("beak_provider", setting)) {
        throw InvalidInputException("Missing Beak provider setting");
    }
    const auto mode = args.size() >= 2 ? args[1].GetValue<string>() : setting.GetValue<string>();
    if (mode != "jev" && mode != "openai" && mode != "auto" && !(explain && mode == "compare")) {
        throw InvalidInputException("Choose jev, openai, auto, or compare (beak_plan only)");
    }
    const auto question = args[0].GetValue<string>();
    const auto choices = args.size() == 3 ? ParseChoices(args[2].GetValue<string>()) : beak::Menu{};
    const auto schema = Inspect(context);
    const auto today = Timestamp::ToString(Timestamp::GetCurrentTimestamp()).substr(0, 10);
    auto run = [&](const string &name) {
        Outcome out{name, {}, {}};
        try {
            Value external;
            if (!context.TryGetCurrentSetting("enable_external_access", external) ||
                !external.GetValue<bool>()) {
                throw beak::ProviderError("DuckDB has disabled external access");
            }
            out.plan = beak::Compile(schema, question, choices, today, beak::Provider(name, out.usage));
            if (out.plan.status == "ok") {
                ReportStatement(out.plan.sql);
            }
        } catch (const beak::ProviderError &error) {
            out.plan.status = "error";
            out.plan.message = error.what();
        }
        return out;
    };
    auto first = run(mode == "openai" ? "openai" : "jev");
    const bool recover = mode == "auto" && (first.plan.status == "unsupported" || first.plan.status == "error");
    auto selected = recover ? run("openai") : first;
    if (explain) {
        auto result = PlanJson(selected);
        if (recover) {
            cJSON_AddItemToObject(result.get(), "first_attempt", PlanJson(first).release());
        } else if (mode == "compare") {
            cJSON_AddItemToObject(result.get(), "openai", PlanJson(run("openai")).release());
        }
        return Serialize(result.get());
    }
    if (selected.plan.status != "ok") {
        throw InvalidInputException("Beak: %s (use beak_plan for details)", selected.plan.message);
    }
    return selected.plan.sql;
}

template <bool EXPLAIN>
void Scalar(DataChunk &chunk, ExpressionState &state, Vector &result) {
    if (chunk.size() != 1) {
        throw InvalidInputException("Ask a single Beak question per statement");
    }
    vector<Value> args;
    for (idx_t i = 0; i < chunk.ColumnCount(); i++) {
        if (chunk.data[i].GetVectorType() != VectorType::CONSTANT_VECTOR) {
            throw InvalidInputException("Beak requires a constant question and options");
        }
        args.push_back(chunk.GetValue(i, 0));
    }
    result.SetValue(0, Value(Ask(state.GetContext(), args, EXPLAIN)));
}

void SchemaFunction(DataChunk &chunk, ExpressionState &state, Vector &result) {
    Value schema(SchemaJson(Inspect(state.GetContext())));
#ifdef BEAK_IDENTIFIERS
    result.Reference(schema, count_t(chunk.size()));
#else
    (void)chunk;
    result.Reference(schema);
#endif
}

// Bind the compiled AST in the caller's transaction, retaining its types and
// privileges. No second connection, model SQL, or row serialization is involved.
unique_ptr<TableRef> ReplaceAsk(ClientContext &context, TableFunctionBindInput &input) {
    auto sql = Ask(context, input.inputs, false);
    return make_uniq<SubqueryRef>(ReportStatement(sql));
}

#ifdef BEAK_EXTENSION_LOADER
using Loader = ExtensionLoader;
#else
struct Loader {
    DatabaseInstance &instance;
    DatabaseInstance &GetDatabaseInstance() { return instance; }
    template <class Function>
    void RegisterFunction(Function function) {
        ExtensionUtil::RegisterFunction(instance, std::move(function));
    }
};
#endif

// Catalog inspection, argument validation and provider requests can fail.
// DuckDB treats exceptions from an infallible scalar as internal errors.
void ConfigureScalar(ScalarFunction &function) {
#ifdef BEAK_IDENTIFIERS
    function.SetVolatile();
    function.SetFallible();
#else
    function.stability = FunctionStability::VOLATILE;
    function.errors = FunctionErrors::CAN_THROW_RUNTIME_ERROR;
#endif
}

void RegisterBeak(Loader &loader) {
    DBConfig::GetConfig(loader.GetDatabaseInstance()).AddExtensionOption(
        "beak_provider", "Beak provider mode (jev, openai, auto)", LogicalType::VARCHAR, Value("jev"));
    ScalarFunction schema("beak_schema", vector<LogicalType>{}, LogicalType::VARCHAR, SchemaFunction);
    ConfigureScalar(schema);
    loader.RegisterFunction(std::move(schema));
    ScalarFunctionSet plans("beak_plan"), sql("beak_sql");
    TableFunctionSet ask("beak_ask");
    for (idx_t n = 1; n <= 3; ++n) {
        vector<LogicalType> types(n, LogicalType::VARCHAR);
        ScalarFunction p("beak_plan", types, LogicalType::VARCHAR, Scalar<true>);
        ScalarFunction s("beak_sql", types, LogicalType::VARCHAR, Scalar<false>);
        ConfigureScalar(p);
        ConfigureScalar(s);
        plans.AddFunction(std::move(p));
        sql.AddFunction(std::move(s));
        TableFunction table("beak_ask", types, nullptr);
        table.bind_replace = ReplaceAsk;
        ask.AddFunction(std::move(table));
    }
    loader.RegisterFunction(std::move(plans));
    loader.RegisterFunction(std::move(sql));
    loader.RegisterFunction(std::move(ask));
}
} // namespace

#ifdef BEAK_EXTENSION_LOADER
void BeakExtension::Load(ExtensionLoader &loader) { RegisterBeak(loader); }
#else
void BeakExtension::Load(DuckDB &db) {
    Loader loader{*db.instance};
    RegisterBeak(loader);
}
#endif

std::string BeakExtension::Name() { return "beak"; }
std::string BeakExtension::Version() const { return "0.1.0"; }
} // namespace duckdb

extern "C" {
#ifdef BEAK_EXTENSION_LOADER
DUCKDB_CPP_EXTENSION_ENTRY(beak, loader) {
    duckdb::BeakExtension extension;
    extension.Load(loader);
}
#else
DUCKDB_EXTENSION_API void beak_init(duckdb::DatabaseInstance &instance) {
    duckdb::DuckDB db(instance);
    duckdb::BeakExtension extension;
    extension.Load(db);
}
DUCKDB_EXTENSION_API const char *beak_version() { return duckdb::DuckDB::LibraryVersion(); }
#endif
}
