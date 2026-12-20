// Linked exclusively into the offline integration-test module, never production.
#include "beak.hpp"

namespace beak {
Decide Provider(const std::string &provider, Usage &usage) {
    return [provider, &usage](const std::string &state, const Tasks &tasks) {
        usage.model = "offline-" + provider;
        ++usage.calls;
        if (state.find("UNSHARED") != std::string::npos) {
            throw ProviderError("Data crossed the metadata boundary");
        }
        if (state.find("recover") != std::string::npos && provider == "jev") {
            throw ProviderError("Simulated provider unavailable");
        }
        const bool grouped = state.find("grouped report") != std::string::npos;
        const bool clarify = state.find("ambiguous") != std::string::npos;
        const bool reject = state.find("reject report") != std::string::npos;
        Menu answers{{"eligibility", "yes"}, {"root", "t0"},
                     {"ambiguity", clarify ? "dataset" : "none"},
                     {"width", grouped ? "2" : "1"}, {"filters", "0"}, {"having", "0"},
                     {"sorts", grouped ? "1" : "0"}, {"sort1", "2desc"}, {"limit", "none"},
                     {"distinct", "no"}, {"join", "inner"}, {"op1", grouped ? "raw" : "count"},
                     {"out1", grouped ? "f3" : "rows"}, {"op2", "sum"}, {"out2", "f1"},
                     {"verify", reject ? "reject" : "pass"}};
        Votes votes;
        for (const auto &task : tasks) {
            auto found = answers.find(task.first);
            if (found == answers.end() || !task.second.options.count(found->second)) {
                throw ProviderError("Unexpected fixture task: " + task.first);
            }
            votes[task.first] = {found->second, {{found->second, 1.0}}, 1.0};
        }
        return votes;
    };
}
} // namespace beak
