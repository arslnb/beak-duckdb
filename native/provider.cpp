#include "beak.hpp"

#if defined(_WIN32) && !defined(NOMINMAX)
#define NOMINMAX
#endif

#if __has_include(<cjson/cJSON.h>)
#include <cjson/cJSON.h>
#else
#include <cJSON.h>
#endif
#include <curl/curl.h>

#include <algorithm>
#include <cmath>
#include <cstdlib>
#include <limits>
#include <memory>
#include <utility>

namespace beak {
namespace {

constexpr const char *JEV_URL = "https://api.typesafe.ai/v1/systemone";
constexpr const char *JEV_MODEL = "jev-1.16.0";
constexpr size_t MAX_REQUEST = 1024 * 1024;
constexpr size_t MAX_RESPONSE = 2 * 1024 * 1024;

struct Reply {
    long status = 0;
    std::string body;
};

// Keep the mock seam private. The compiler receives only a bounded Decide callable.
using Transport = std::function<Reply(const std::string &)>;
using Json = std::unique_ptr<cJSON, decltype(&cJSON_Delete)>;

[[noreturn]] void Invalid() {
    throw ProviderError("The provider returned an invalid choice response.");
}

cJSON *Checked(cJSON *item) {
    if (!item) {
        throw ProviderError("Could not create the provider request.");
    }
    return item;
}

Json Parse(const std::string &text) {
    // cJSON represents strings as NUL-terminated C strings. Reject truncation,
    // trailing documents and non-object roots before reading any choice IDs.
    if (text.empty() || text.size() > MAX_RESPONSE || text.find('\0') != std::string::npos ||
        text.find("\\u0000") != std::string::npos) {
        Invalid();
    }
    Json parsed(cJSON_ParseWithLengthOpts(text.c_str(), text.size() + 1, nullptr, true), cJSON_Delete);
    if (!cJSON_IsObject(parsed.get())) {
        Invalid();
    }
    return parsed;
}

std::string Print(const cJSON *object) {
    std::unique_ptr<char, decltype(&cJSON_free)> text(cJSON_PrintUnformatted(object), cJSON_free);
    if (!text) {
        throw ProviderError("Could not encode the provider request.");
    }
    return text.get();
}

void ValidateInput(const std::string &state, const Tasks &tasks) {
    size_t remaining = MAX_REQUEST;
    auto consume = [&](const std::string &s) {
        if (s.empty() || s.size() > remaining || s.find('\0') != std::string::npos) {
            throw ProviderError("Invalid or oversized provider input.");
        }
        remaining -= s.size();
    };
    consume(state);
    if (tasks.empty() || tasks.size() > 64) {
        throw ProviderError("Expected 1 to 64 decisions per request.");
    }
    for (const auto &[id, task] : tasks) {
        consume(id);
        consume(task.prompt);
        if (task.options.empty() || task.options.size() > 200) {
            throw ProviderError("Expected 1 to 200 choices per decision.");
        }
        for (const auto &[key, label] : task.options) {
            consume(key);
            consume(label);
        }
    }
}

std::string RequestBody(const std::string &state, const Tasks &tasks) {
    Json input(Checked(cJSON_CreateObject()), cJSON_Delete);
    Checked(cJSON_AddStringToObject(input.get(), "state", state.c_str()));
    auto *questions = Checked(cJSON_AddObjectToObject(input.get(), "questions"));
    for (const auto &[id, task] : tasks) {
        auto *question = Checked(cJSON_AddObjectToObject(questions, id.c_str()));
        Checked(cJSON_AddStringToObject(question, "type", "choice"));
        Checked(cJSON_AddStringToObject(question, "instructions", task.prompt.c_str()));
        auto *options = Checked(cJSON_AddObjectToObject(question, "criteria"));
        for (const auto &[key, label] : task.options) {
            Checked(cJSON_AddStringToObject(options, key.c_str(), label.c_str()));
        }
    }
    Checked(cJSON_AddStringToObject(input.get(), "model", JEV_MODEL));
    return Print(input.get());
}

const cJSON *Member(const cJSON *object, const std::string &key) {
    if (!cJSON_IsObject(object)) {
        Invalid();
    }
    const cJSON *found = nullptr;
    for (auto *item = object->child; item; item = item->next) {
        if (key == item->string) {
            if (found) {
                Invalid();
            }
            found = item;
        }
    }
    if (!found) {
        Invalid();
    }
    return found;
}

std::string StringValue(const cJSON *item) {
    if (!cJSON_IsString(item) || !item->valuestring) {
        Invalid();
    }
    return item->valuestring;
}

double Probability(const cJSON *item) {
    if (!cJSON_IsNumber(item) || !(item->valuedouble >= 0 && item->valuedouble <= 1)) {
        Invalid();
    }
    return item->valuedouble;
}

int64_t Tokens(const cJSON *item) {
    if (!cJSON_IsNumber(item) || !(item->valuedouble >= 0 && item->valuedouble <= 9007199254740991.0)
        || item->valuedouble != std::floor(item->valuedouble)) {
        Invalid();
    }
    return static_cast<int64_t>(item->valuedouble);
}

void RecordUsage(const cJSON *data, Usage &usage) {
    const auto *counts = Member(data, "usage");
    const int64_t input = Tokens(Member(counts, "input_tokens"));
    const int64_t output = Tokens(Member(counts, "output_tokens"));
    constexpr auto max = std::numeric_limits<int64_t>::max();
    if (usage.calls == max || usage.input_tokens > max - input || usage.output_tokens > max - output) {
        Invalid();
    }
    ++usage.calls;
    usage.input_tokens += input;
    usage.output_tokens += output;
}

Vote JevVote(const cJSON *answer, const Menu &options) {
    if (StringValue(Member(answer, "type")) != "choice") {
        Invalid();
    }
    Vote result;
    result.choice = StringValue(Member(answer, "choice"));
    result.confidence = Probability(Member(answer, "confidence"));
    const auto *scores = Member(answer, "probabilities");
    if (!cJSON_IsObject(scores) || !options.count(result.choice)) {
        Invalid();
    }
    double sum = 0, best = 0;
    for (auto *item = scores->child; item; item = item->next) {
        const double p = Probability(item);
        if (!options.count(item->string) || !result.probabilities.emplace(item->string, p).second) {
            Invalid();
        }
        sum += p;
        best = std::max(best, p);
    }
    if (result.probabilities.size() != options.size() || std::abs(sum - 1.0) > 0.005000001 ||
        result.probabilities.at(result.choice) != best) {
        Invalid();
    }
    return result;
}

Votes Decode(const std::string &response, const Tasks &tasks, Usage &usage) {
    auto data = Parse(response);
    if (StringValue(Member(data.get(), "model")) != JEV_MODEL) {
        Invalid();
    }
    // A completed request may incur usage even if its choices fail validation.
    RecordUsage(data.get(), usage);
    const auto *answers = Member(data.get(), "answers");
    if (!cJSON_IsObject(answers) || cJSON_GetArraySize(answers) != static_cast<int>(tasks.size())) {
        Invalid();
    }
    Votes votes;
    for (const auto &[id, task] : tasks) {
        votes.emplace(id, JevVote(Member(answers, id), task.options));
    }
    return votes;
}

size_t Receive(char *bytes, size_t size, size_t count, void *output) noexcept {
    auto &body = *static_cast<std::string *>(output);
    if (!size || count > (MAX_RESPONSE - body.size()) / size) {
        return 0;
    }
    try {
        body.append(bytes, size * count);
        return size * count;
    } catch (...) {
        return 0;
    }
}

struct CurlRuntime {
    CurlRuntime() {
        if (curl_global_init(CURL_GLOBAL_DEFAULT) != CURLE_OK) {
            throw ProviderError("Could not initialize HTTPS.");
        }
    }
    ~CurlRuntime() { curl_global_cleanup(); }
};

Reply Https(const std::string &body) {
    const char *key = std::getenv("TYPESAFE_API_KEY");
    if (!key || !*key) {
        throw ProviderError("Set TYPESAFE_API_KEY to use Jev.");
    }
    const std::string token(key);
    if (token.size() > 8192 || std::any_of(token.begin(), token.end(), [](unsigned char ch) {
            return ch < 33 || ch > 126;
        })) {
        throw ProviderError("Invalid provider API key.");
    }

    static const CurlRuntime runtime;
    std::unique_ptr<curl_slist, decltype(&curl_slist_free_all)> headers(nullptr, curl_slist_free_all);
    auto add_header = [&](const std::string &line) {
        auto *updated = curl_slist_append(headers.get(), line.c_str());
        if (!updated) {
            throw ProviderError("Could not initialize request headers.");
        }
        headers.release();
        headers.reset(updated);
    };
    add_header("Content-Type: application/json");
    add_header("Authorization: Bearer " + token);
    std::unique_ptr<CURL, decltype(&curl_easy_cleanup)> client(curl_easy_init(), curl_easy_cleanup);
    if (!client) {
        throw ProviderError("Could not create HTTPS client.");
    }
    Reply reply;
    auto set = [&](CURLoption option, auto value) {
        if (curl_easy_setopt(client.get(), option, value) != CURLE_OK) {
            throw ProviderError("Could not configure secure provider transport.");
        }
    };
    set(CURLOPT_URL, JEV_URL);
#if LIBCURL_VERSION_NUM >= 0x075500
    set(CURLOPT_PROTOCOLS_STR, "https");
#else
    set(CURLOPT_PROTOCOLS, static_cast<long>(CURLPROTO_HTTPS));
#endif
    set(CURLOPT_PROXY, "");
    set(CURLOPT_FOLLOWLOCATION, 0L);
    set(CURLOPT_SSL_VERIFYPEER, 1L);
    set(CURLOPT_SSL_VERIFYHOST, 2L);
    set(CURLOPT_NOSIGNAL, 1L);
    set(CURLOPT_CONNECTTIMEOUT, 10L);
    set(CURLOPT_TIMEOUT, 20L);
    set(CURLOPT_HTTPHEADER, headers.get());
    set(CURLOPT_POSTFIELDSIZE_LARGE, static_cast<curl_off_t>(body.size()));
    set(CURLOPT_POSTFIELDS, body.c_str());
    set(CURLOPT_WRITEFUNCTION, Receive);
    set(CURLOPT_WRITEDATA, &reply.body);
    if (curl_easy_perform(client.get()) != CURLE_OK ||
        curl_easy_getinfo(client.get(), CURLINFO_RESPONSE_CODE, &reply.status) != CURLE_OK) {
        throw ProviderError("Could not complete the provider HTTPS request.");
    }
    return reply;
}

Decide MakeProvider(Usage &usage, Transport send) {
    return [&usage, send = std::move(send)](const std::string &state, const Tasks &tasks) -> Votes {
        ValidateInput(state, tasks);
        const auto body = RequestBody(state, tasks);
        if (body.size() > MAX_REQUEST) {
            throw ProviderError("The provider request is too large. Use a smaller batch.");
        }
        usage.model = JEV_MODEL;
        const Reply reply = send(body);
        if (reply.status != 200) {
            throw ProviderError("Provider request failed (HTTP " + std::to_string(reply.status) + ").");
        }
        return Decode(reply.body, tasks, usage);
    };
}

} // namespace

Decide Provider(Usage &usage) {
    return MakeProvider(usage, Https);
}

} // namespace beak
