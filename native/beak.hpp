#pragma once

#include <cstdint>
#include <functional>
#include <map>
#include <stdexcept>
#include <string>
#include <vector>

namespace beak {
using Menu = std::map<std::string, std::string>;
struct Task {
    std::string prompt;
    Menu options;
};
using Tasks = std::map<std::string, Task>;
struct Vote {
    std::string choice;
    std::map<std::string, double> probabilities;
    double confidence = 0;
};
using Votes = std::map<std::string, Vote>;
using Decide = std::function<Votes(const std::string &state, const Tasks &tasks)>;
struct Usage {
    std::string model;
    int64_t calls = 0, input_tokens = 0, output_tokens = 0;
};
struct ProviderError : std::runtime_error {
    using std::runtime_error::runtime_error;
};
// provider is "jev" or "openai". Usage must outlive the callable.
Decide Provider(const std::string &provider, Usage &usage);

struct Column {
    std::string name, type;
    bool primary = false;
};
struct Table {
    std::string name;
    std::vector<Column> columns;
};
struct Link {
    std::string left, right;
    std::vector<std::pair<std::string, std::string>> pairs;
    bool declared = true;
};
struct Schema {
    std::vector<Table> tables;
    std::vector<Link> links;
};
struct Plan {
    std::string status, message, sql;
    std::string key;
    Menu options;
    Menu decisions;
};
// Returns ok, clarify, unsupported. Exceptions for transport errors propagate.
Plan Compile(const Schema &schema, const std::string &question, const Menu &choices,
             const std::string &today, const Decide &decide);
} // namespace beak
