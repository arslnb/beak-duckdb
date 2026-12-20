// Synthetic decisions only. The test binary does not link a provider.
#include "beak.hpp"
#include <iostream>

namespace {
using namespace beak;
using std::string;

void Check(bool ok, const string &reason) {
    if (!ok) throw std::runtime_error(reason);
}

struct Script {
    Menu picks{{"eligibility", "yes"}, {"ambiguity", "none"}, {"root", "t0"},
               {"width", "1"}, {"filters", "0"}, {"having", "0"}, {"sorts", "0"},
               {"distinct", "no"}, {"join", "inner"}, {"limit", "none"},
               {"out1", "rows"}, {"op1", "count"}, {"combine", "and"}, {"verify", "pass"}};
    Menu labels;
    string weak;
    int calls = 0, checks = 0;

    Plan Run(const Schema &schema, const string &question, const Menu &choices = {}) {
        return Compile(schema, question, choices, "2026-01-01", [this](const string &state, const Tasks &tasks) {
            ++calls;
            Check(state.find("User question") != string::npos, "lost user request");
            Check(state.find("PrivateLabel") == string::npos, "enum label in prompt");
            Check(tasks.size() <= 64, "task batch too large");
            size_t options = 0;
            Votes votes;
            for (const auto &item : tasks) {
                const auto &name = item.first;
                const auto &menu = item.second.options;
                options += menu.size();
                Check(menu.size() >= 2 && menu.size() <= 200, "option count");
                if (name == "verify") {
                    ++checks;
                    Check(tasks.size() == 1 && state.find("SELECT ") != string::npos, "independent verifier");
                }
                string answer;
                if (labels.count(name)) {
                    for (const auto &choice : menu) if (choice.second == labels.at(name)) answer = choice.first;
                } else if (picks.count(name)) answer = picks.at(name);
                else if (name.find("use_") == 0) answer = name == "use_f191" ? "yes" : "no";
                Check(menu.count(answer) == 1, "missing script choice for " + name + " (" + answer + ")");
                const double probability = weak == name ? 0.52 : 1.0;
                votes[name] = {answer, {{answer, probability}}, probability};
            }
            Check(options <= 800, "combined option count");
            return votes;
        });
    }
};

Schema Instruments() {
    return {{
        {"readings", {{"id", "INTEGER", true}, {"site_id", "INTEGER"},
                      {"measured_at", "TIMESTAMP_NS"}, {"amount", "DECIMAL(12,2)"},
                      {"remark", "VARCHAR"}, {"flag", "ENUM('PrivateLabel', 'other')"}}},
        {"sites", {{"id", "INTEGER", true}, {"label", "VARCHAR"}, {"zone_id", "BIGINT"}}},
        {"zones", {{"id", "BIGINT", true}, {"title", "VARCHAR"}}}
    }, {}};
}

void CountsAndClarification() {
    auto schema = Instruments();
    Script count;
    auto plan = count.Run(schema, "How many readings?");
    Check(plan.status == "ok" && plan.sql == "SELECT count(*)\nFROM \"readings\"", "count");
    Check(count.checks == 1 && count.calls == 3, "outline, columns and verifier");
    Script ambiguous;
    ambiguous.picks["ambiguity"] = "dataset";
    plan = ambiguous.Run(schema, "How many records?");
    Check(plan.status == "clarify" && plan.key == "dataset" && plan.options.count("sites") &&
            plan.sql.empty() && ambiguous.calls == 1, "missing source clarification");
    plan = ambiguous.Run(schema, "How many records?", {{"dataset", "sites"}});
    Check(plan.sql == "SELECT count(*)\nFROM \"sites\"", "user's dataset correction was ignored");
    count.weak = "root";
    Check(count.Run(schema, "Count records").key == "dataset", "weak source");
    Script invalid;
    plan = invalid.Run(schema, "Count records", {{"dataset", "absent"}});
    Check(plan.status == "unsupported" && !invalid.calls && plan.sql.empty(), "unrecognized dataset");
}

void GroupedJoin() {
    Script grouped;
    for (const auto &pair : Menu{{"width","3"},{"out1","f10"},{"op1","raw"},{"out2","f2"},
             {"op2","month"},{"out3","f3"},{"op3","sum"},{"sorts","2"},{"sort1","3desc"},
             {"sort2","1asc"},{"limit","n4"},{"filters","2"},{"where1","f3"},{"where2","f2"},
             {"having","1"}}) grouped.picks[pair.first] = pair.second;
    grouped.labels["condition1"] = R"sql("readings"."amount" > 1.25)sql";
    grouped.labels["condition2"] = R"sql(year("readings"."measured_at") = 2025)sql";
    grouped.labels["h1"] = R"sql(sum("readings"."amount") >= 7)sql";
    auto plan = grouped.Run(Instruments(), "Top 4 zones by monthly totals for amounts above 1.25 in 2025, "
                                           "requiring totals of at least 7, breaking ties by zone.");
    Check(plan.status == "ok" && grouped.checks == 1, "monthly report: " + plan.message);
    Check(plan.sql == R"sql(SELECT "zones"."title", CAST(date_trunc('month', "readings"."measured_at") AS DATE), sum("readings"."amount")
FROM "readings"
JOIN "sites" ON "readings"."site_id" = "sites"."id"
JOIN "zones" ON "sites"."zone_id" = "zones"."id"
WHERE "readings"."amount" > 1.25 AND year("readings"."measured_at") = 2025
GROUP BY 1, 2
HAVING sum("readings"."amount") >= 7
ORDER BY 3 DESC NULLS LAST, 1 ASC NULLS LAST
LIMIT 4)sql", "grouped report with inferred bridge: " + plan.sql);
}

void CompositeAndDisconnected() {
    Schema schema{{
        {"tests", {{"lab", "INTEGER"}, {"person", "INTEGER"}}},
        {"people", {{"lab", "INTEGER", true}, {"id", "INTEGER", true}, {"nickname", "VARCHAR"}}}
    }, {{"tests", "people", {{"LAB", "lab"}, {"person", "ID"}}}}};
    Script detail;
    detail.picks["out1"] = "f4";
    detail.picks["op1"] = "raw";
    detail.picks["join"] = "left";
    auto plan = detail.Run(schema, "Give the nickname for each test, including unmatched tests.");
    Check(plan.sql == R"sql(SELECT "people"."nickname"
FROM "tests"
LEFT JOIN "people" ON "tests"."lab" = "people"."lab" AND "tests"."person" = "people"."id")sql",
          "composite join");
    schema.links.clear();
    schema.tables[0].columns[1].name = "people_id";
    plan = detail.Run(schema, "Give the nickname for each test.");
    Check(plan.status == "unsupported" && plan.sql.empty(), "shortened a composite key");
}

void CalendarWindows() {
    Script report;
    report.picks["filters"] = "1";
    report.picks["where1"] = "f2";
    report.labels["condition1"] =
        R"sql((CAST("readings"."measured_at" AS DATE) > current_date - 30 AND CAST("readings"."measured_at" AS DATE) <= current_date))sql";
    auto plan = report.Run(Instruments(), "Count readings in the last 30 days");
    Check(plan.status == "ok" && plan.sql.find(report.labels.at("condition1")) != string::npos,
          "rolling days");
    report.labels["condition1"] =
        R"sql(("readings"."measured_at" >= date_trunc('month', current_date) - INTERVAL 3 month AND "readings"."measured_at" < date_trunc('month', current_date)))sql";
    plan = report.Run(Instruments(), "Count readings in the previous 3 months");
    Check(plan.status == "ok" && plan.sql.find(report.labels.at("condition1")) != string::npos,
          "completed months");
    plan = report.Run(Instruments(), "Count readings on 2025-02-29");
    Check(plan.status == "unsupported" && plan.sql.empty(), "accepted an invalid calendar day");
}

void RolesAndLiterals() {
    Schema schema{{
        {"movements", {{"source", "INT"}, {"dest", "INT"}}},
        {"where", {{"key", "INT", true}, {"site\"title", "VARCHAR"}}}
    }, {{"movements", "where", {{"source", "key"}}}, {"movements", "where", {{"dest", "key"}}}}};
    Script role;
    role.picks["path1"] = "p1";
    role.picks["out1"] = "f3";
    role.picks["op1"] = "raw";
    role.picks["filters"] = "1";
    role.picks["where1"] = "f3";
    role.labels["condition1"] = R"sql(lower(CAST("where"."site""title" AS VARCHAR)) = lower('O''Brien; Cedar'))sql";
    auto plan = role.Run(schema, "List destination titles matching 'O'Brien; Cedar'.");
    Check(plan.sql == R"sql(SELECT "where"."site""title"
FROM "movements"
JOIN "where" ON "movements"."dest" = "where"."key"
WHERE lower(CAST("where"."site""title" AS VARCHAR)) = lower('O''Brien; Cedar'))sql", "quoted labels and join role");
    role.picks["path1"] = "none";
    plan = role.Run(schema, "List titles matching 'O'Brien; Cedar'.");
    Check(plan.status == "unsupported" && plan.sql.empty(), "ambiguous join choice");
}

void FailClosed() {
    auto schema = Instruments();
    Script unsupported;
    unsupported.picks["eligibility"] = "unsupported";
    Check(unsupported.Run(schema, "Change readings").status == "unsupported" &&
          unsupported.calls == 1, "eligibility");
    Script bad;
    bad.picks["op1"] = "sum";
    bad.picks["out1"] = "f4";
    Check(bad.Run(schema, "Add the text field").status == "unsupported", "invalid type");
    Script missing;
    missing.picks["filters"] = "1";
    missing.picks["where1"] = "f3";
    auto plan = missing.Run(schema, "Count readings over the threshold");
    Check(plan.status == "unsupported" && plan.sql.empty(), "invented numeric literal");
    Script veto;
    veto.picks["verify"] = "reject";
    plan = veto.Run(schema, "How many readings?");
    Check(plan.status == "unsupported" && plan.sql.empty() && veto.checks == 1, "ignored veto");
    veto.picks["verify"] = "pass";
    veto.weak = "verify";
    Check(veto.Run(schema, "How many readings?").sql.empty(), "accepted weak review");
    for (bool missing_score : {false, true}) {
        try {
            Compile(schema, "Count", {}, "2025-06-07", [=](const string &, const Tasks &tasks) {
                Votes invalid;
                for (const auto &[id, task] : tasks) {
                    invalid[id].choice = missing_score ? task.options.begin()->first : "not an option";
                }
                return invalid;
            });
            throw std::runtime_error("invalid decision accepted");
        } catch (const ProviderError &error) {
            Check(string(error.what()) == (missing_score ? "Invalid decision probability."
                                                          : "Provider returned an invalid decision."),
                  "wrong decision error");
        }
    }
}

void WideSchema() {
    Table table{"wide", {}};
    for (size_t i = 0; i < 240; ++i) table.columns.push_back({"v" + std::to_string(i), "DOUBLE"});
    Script wide;
    wide.picks["out1"] = "f191";
    wide.picks["op1"] = "avg";
    auto plan = wide.Run({{table}, {}}, "Average v191");
    Check(plan.sql == "SELECT avg(\"wide\".\"v191\")\nFROM \"wide\"", "wide schema shortlist");
}
} // namespace

int main() {
    try {
        CountsAndClarification();
        GroupedJoin();
        CompositeAndDisconnected();
        CalendarWindows();
        RolesAndLiterals();
        FailClosed();
        WideSchema();
        std::cout << "Native planner tests passed\n";
        return 0;
    } catch (const std::exception &error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
