// Standalone test target. Including the implementation keeps the in-memory
// transport private. No fixture invokes HTTPS or reads environment variables.
#include "provider.cpp"

#include <iostream>

namespace {
using namespace beak;

const Tasks tasks = {
    {"bucket", {"Select an interval", {{"d", "Day"}, {"w", "Week"}}}},
    {"metric", {"Select a metric", {{"a", "Mean \"temperature\""}, {"s", "Total"}}}},
};
const std::string state = "SYNTHETIC-ONLY\nObservations → degrees °C";
const std::string jev_result = R"({
    "model":"jev-1.16.0","usage":{"input_tokens":51,"output_tokens":12},
    "answers":{
        "bucket":{"type":"choice","choice":"w","confidence":0.65,"probabilities":{"w":0.8,"d":0.2}},
        "metric":{"type":"choice","choice":"a","confidence":1,"probabilities":{"a":1,"s":0}}
    }
})";
const std::string openai_result = R"({
    "model":"model-under-test","status":"completed",
    "usage":{"input_tokens":81,"output_tokens":5},
    "output":[{"type":"reasoning"},{"type":"message","role":"assistant",
        "content":[{"type":"output_text","text":"{\"bucket\":\"w\",\"metric\":\"a\"}"}]}]
})";

void Check(bool ok, const char *reason) {
    if (!ok) {
        throw std::runtime_error(reason);
    }
}

std::string Replace(std::string json, const std::string &original, const std::string &replacement) {
    const size_t pos = json.find(original);
    Check(pos != std::string::npos, "Invalid fixture");
    return json.replace(pos, original.size(), replacement);
}

template <class Run>
void Reject(Run run) {
    try {
        run();
    } catch (const ProviderError &error) {
        Check(std::string(error.what()).find("SYNTHETIC-ONLY") == std::string::npos,
              "Error leaked private content");
        return;
    }
    throw std::runtime_error("Expected a provider error");
}

void CheckMenus(const cJSON *data) {
    Check(StringValue(Member(data, "state")) == state, "Shared state was changed");
    const auto *questions = Member(data, "questions");
    Check(cJSON_GetArraySize(questions) == 2, "Unexpected task count");
    for (const auto &[id, task] : tasks) {
        const auto *question = Member(questions, id);
        Check(StringValue(Member(question, "type")) == "choice", "Unexpected question type");
        Check(StringValue(Member(question, "instructions")) == task.prompt, "Missing prompt");
        const auto *criteria = Member(question, "criteria");
        for (const auto &[key, label] : task.options) {
            Check(StringValue(Member(criteria, key)) == label, "Wrong criterion");
        }
    }
}

void JevBatch() {
    Usage usage;
    auto send = [](const std::string &url, const std::string &body) {
        Check(url == "https://api.typesafe.ai/v1/systemone", "Unexpected Jev origin");
        auto request = Parse(body);
        Check(StringValue(Member(request.get(), "model")) == "jev-1.16.0", "Wrong Jev model");
        CheckMenus(request.get());
        return Reply{200, jev_result};
    };
    auto decide = MakeProvider("jev", usage, send, []() -> std::string {
        throw std::runtime_error("Jev should never inspect OpenAI configuration");
    });
    Check(usage.calls == 0, "Unexpected call at startup");
    for (int i = 1; i <= 2; ++i) {
        const auto votes = decide(state, tasks);
        Check(votes.size() == 2 && votes.at("bucket").choice == "w" &&
                  votes.at("metric").choice == "a", "Wrong Jev selections");
        Check(votes.at("bucket").probabilities.at("d") == 0.2 &&
                  votes.at("bucket").confidence == 0.65, "Wrong confidence scores");
        Check(usage.model == "jev-1.16.0" && usage.calls == i &&
                  usage.input_tokens == i * 51 && usage.output_tokens == i * 12,
              "Wrong Jev usage totals");
    }
}

void OpenAIBatch() {
    Usage usage;
    int config_reads = 0;
    auto send = [](const std::string &url, const std::string &body) {
        Check(url == "https://api.openai.com/v1/responses", "Unexpected OpenAI origin");
        auto request = Parse(body);
        Check(StringValue(Member(request.get(), "model")) == "model-under-test", "Wrong model");
        Check(cJSON_IsFalse(Member(request.get(), "store")), "Request storage enabled");
        auto input = Parse(StringValue(Member(request.get(), "input")));
        CheckMenus(input.get());
        const auto *format = Member(Member(request.get(), "text"), "format");
        Check(StringValue(Member(format, "type")) == "json_schema" &&
                  cJSON_IsTrue(Member(format, "strict")), "Unbounded model output");
        const auto *schema = Member(format, "schema");
        Check(cJSON_IsFalse(Member(schema, "additionalProperties")), "Free-form answers allowed");
        const auto *required = Member(schema, "required");
        const auto *properties = Member(schema, "properties");
        Check(cJSON_GetArraySize(required) == 2 && cJSON_GetArraySize(properties) == 2,
              "Not all choices were required");
        for (const auto &[id, task] : tasks) {
            const auto *options = Member(Member(properties, id), "enum");
            Check(cJSON_GetArraySize(options) == 2, "Choice enumeration missing");
            for (auto *item = options->child; item; item = item->next) {
                Check(task.options.count(StringValue(item)) == 1, "Choice outside menu");
            }
        }
        return Reply{200, openai_result};
    };
    auto decide = MakeProvider("openai", usage, send, [&] {
        ++config_reads;
        return "model-under-test";
    });
    Check(config_reads == 0, "Model configuration read at startup");
    const auto votes = decide(state, tasks);
    Check(config_reads == 1 && usage.model == "model-under-test", "Wrong override handling");
    Check(usage.calls == 1 && usage.input_tokens == 81 && usage.output_tokens == 5,
          "Wrong OpenAI usage totals");
    Check(votes.at("bucket").choice == "w" && votes.at("metric").choice == "a",
          "Wrong OpenAI selections");
    Check(votes.at("metric").probabilities.empty(), "Unexpected simulated probabilities");
}

void Rejections() {
    auto reject = [](const std::string &provider, const std::string &body, long status = 200) {
        Usage usage;
        int calls = 0;
        auto send = [&](const std::string &, const std::string &) {
            ++calls;
            return Reply{status, body};
        };
        auto decide = MakeProvider(provider, usage, send, [] { return "model-under-test"; });
        Reject([&] { decide(state, tasks); });
        Check(calls == 1, "Unexpected automatic retry");
        if (status != 200) {
            Check(!usage.calls, "Recorded token usage for a rejected HTTP request");
        }
    };
    for (long code : {301L, 401L, 429L, 503L}) {
        reject("jev", "SYNTHETIC-ONLY", code);
        reject("openai", "SYNTHETIC-ONLY", code);
    }
    reject("jev", "SYNTHETIC-ONLY");
    reject("jev", jev_result + "{}");
    reject("jev", std::string(MAX_RESPONSE + 1, 'a'));
    for (const auto &[from, to] : Menu{
            {"jev-1.16.0", "other-model"}, {"\"choice\":\"w\"", "\"choice\":\"d\""},
            {"\"d\":0.2", "\"q\":0.2"}, {"\"s\":0", "\"a\":0"},
            {"\"confidence\":0.65", "\"confidence\":-1"}, {"\"w\":0.8", "\"w\":0.9"},
            {"\"bucket\"", "\"another\""}, {"\"metric\"", "\"bucket\""},
            {"\"input_tokens\":51", "\"input_tokens\":2.5"}, {"\"output_tokens\":12", "\"output_tokens\":true"},
            {"\"type\":\"choice\"", "\"type\":\"text\""}}) {
        reject("jev", Replace(jev_result, from, to));
    }
    for (const auto &[from, to] : Menu{
            {"completed", "incomplete"}, {"output_text", "refusal"}, {"assistant", "user"},
            {"reasoning", "tool_call"}, {"81", "-10"}, {"metric", "bucket"},
            {R"(\"w\")", R"(\"SYNTHETIC-ONLY\")"}, {R"(\"a\")", R"(\"a\\u0000abc\")"},
            {R"(\"a\"})", R"(\"a\",\"sql\":\"SYNTHETIC-ONLY\"})"}}) {
        reject("openai", Replace(openai_result, from, to));
    }
}

void InputLimits() {
    Usage usage;
    auto send = [](const std::string &, const std::string &) -> Reply {
        throw std::runtime_error("Transport received an invalid request");
    };
    auto no_config = []() -> std::string {
        throw std::runtime_error("Should validate inputs before accessing configuration");
    };
    Reject([&] { MakeProvider("other", usage, send, no_config); });
    auto decide = MakeProvider("openai", usage, send, no_config);
    Reject([&] { decide(state, {}); });
    Reject([&] { decide("", tasks); });
    Reject([&] { decide(state, {{"empty", {"Pick", {}}}}); });
    Reject([&] { decide(std::string("bad\0input", 9), tasks); });
    Reject([&] { decide(std::string(MAX_REQUEST, 'x'), tasks); });
    auto invalid = MakeProvider("openai", usage, send, [] { return "SYNTHETIC-ONLY\n"; });
    Reject([&] { invalid(state, tasks); });
    std::string buffer(MAX_RESPONSE - 1, 'x');
    char two[2] = {'a', 'b'};
    Check(Receive(two, 1, 2, &buffer) == 0, "Response limit bypassed");
    Check(Receive(two, 1, 1, &buffer) == 1, "Wrong upper response limit");
}
} // namespace

int main() {
    try {
        JevBatch();
        OpenAIBatch();
        Rejections();
        InputLimits();
    } catch (const std::exception &error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
    return 0;
}
