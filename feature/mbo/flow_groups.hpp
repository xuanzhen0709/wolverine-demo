#pragma once

#include "flow_fields.hpp"

#include <algorithm>
#include <array>
#include <cstdint>
#include <string>
#include <vector>

// Index tables and per-row scratch structures of the flow family (the former
// feature/mbo 394-column module, without snapclose).
namespace feature::mbo::flow {

using Values = std::array<double, field_count>;

inline int field_id(const std::string &name) {
    const auto at = std::lower_bound(field_names.begin(), field_names.end(), name);
    return at != field_names.end() && *at == name ? static_cast<int>(at - field_names.begin()) : -1;
}

template <size_t N>
using Indices = std::array<int, N>;

template <size_t N>
Indices<N> indices(const std::string &prefix, const std::array<const char *, N> &measures,
                   const std::string &suffix = "") {
    Indices<N> out{};
    for (size_t i = 0; i < N; ++i) out[i] = field_id(prefix + measures[i] + suffix);
    return out;
}

inline constexpr std::array<const char *, 3> m3 = {"ct", "size", "amt"};
inline constexpr std::array<const char *, 4> m4 = {"ct", "size", "amt", "sqsize"};
inline constexpr std::array<const char *, 5> m5 = {"ct", "size", "amt", "sqsize", "sqamt"};
inline constexpr std::array<const char *, 11> m11 = {
    "ct", "size", "amt", "sqsize", "sqamt", "tauct", "tausize", "sqtauct",
    "sqtausize", "logsize", "entsize"
};

// Column indices of every measure group, resolved from the field names once.
struct FieldGroups {
    Indices<11> flow[2][3];        // [side][stream: 0 order, 1 cancel, 2 trade]
    Indices<4> fast[2][3];
    Indices<5> large_order[2][3];  // [side][threshold]
    Indices<3> large_trade[2][3];
    Indices<3> range[2][2][3];     // [side][stream][distance]
    Indices<3> cancel_history[2][2]; // [side][filled before cancel]
    Indices<3> young_cancel[2][2]; // [side][age window]
    Indices<3> passive[2][2];
    Indices<3> periodic[2][2];     // [side][period]
    Indices<3> pattern[2][2][5];   // [side][stream: 0 order, 1 trade group][pattern]
    Indices<3> zero[2];
    Indices<7> sweep[2];
    Indices<6> merge[2];
    Indices<2> fill[2];
    Indices<2> improvement[2];
    Indices<2> fill_history[2];
    Indices<3> total[2];
    Indices<2> ages[2];
    Indices<3> young[2][3];        // [side][age window]
    Indices<4> depth[2][3];        // [side][distance]
    Indices<2> levels[2][3];       // [side][level count]

    FieldGroups() {
        const std::array<const char *, 3> limits = {"20bp", "50bp", "100bp"};
        const std::array<const char *, 3> amounts = {"2w", "10w", "50w"};
        const std::array<const char *, 5> patterns = {"1", "10s", "10x", "50x", "111x"};
        const std::array<const char *, 3> age_names = {"5s", "1m", "10m"};
        for (int s = 0; s < 2; ++s) {
            const std::string side = s == 0 ? "b" : "a";
            const std::string trade_side = s == 0 ? "b" : "s";
            for (int k = 0; k < 3; ++k) {
                const std::string prefix = k == 2 ? trade_side + "t" : side + (k == 0 ? "o" : "c");
                flow[s][k] = indices(prefix, m11);
                fast[s][k] = indices(prefix + "f", m4);
            }
            for (int k = 0; k < 3; ++k) {
                large_order[s][k] = indices(side + "o", m5, amounts[k]);
                large_trade[s][k] = indices(trade_side + "t", m3, amounts[k]);
                for (int stream = 0; stream < 2; ++stream) {
                    range[s][stream][k] = indices(side + (stream == 0 ? "o" : "c"),
                        std::array<const char *, 3>{"ct", "size", "sqsize"}, limits[k]);
                }
                young[s][k] = indices(side + "age" + age_names[k], m3);
                const auto bp = std::string(limits[k]);
                depth[s][k] = {field_id(side + "c" + bp + "s"), field_id(side + "v" + bp + "s"),
                              field_id(side + "agect" + bp), field_id(side + "agesize" + bp)};
                const auto level = std::to_string(std::array<int, 3>{2, 5, 10}[k]);
                levels[s][k] = {field_id(side + "c" + level + "s"), field_id(side + "v" + level + "s")};
            }
            for (int k = 0; k < 2; ++k) {
                cancel_history[s][k] = indices(side + "c" + (k == 0 ? "nf" : "pf"), m3);
                const std::string age = k == 0 ? "5s" : "1min";
                young_cancel[s][k] = indices(side + "c", m3, age);
                passive[s][k] = indices(side + "p", m3, age);
                periodic[s][k] = indices(side + "c", m3, k == 0 ? "p1s" : "p3s");
                for (int j = 0; j < 5; ++j) {
                    pattern[s][k][j] = indices((k == 0 ? side + "o" : trade_side + "t") + patterns[j], m3);
                }
            }
            zero[s] = indices(side + "mo", std::array<const char *, 3>{"ct", "size", "sqsize"});
            sweep[s] = indices(trade_side + "tswp",
                std::array<const char *, 7>{"ct", "3ct", "size", "amt", "lvl", "sqlvl", "range"});
            merge[s] = indices(trade_side + "tm",
                std::array<const char *, 6>{"ct", "size", "amt", "sqct", "sqsize", "aggct"});
            fill[s] = indices(trade_side + "t", std::array<const char *, 2>{"fillct", "sqfillct"});
            improvement[s] = indices(side + "o", std::array<const char *, 2>{"ct", "size"}, "0");
            fill_history[s] = indices(side + "c", std::array<const char *, 2>{"filledsize", "fillrsum"});
            total[s] = indices("t" + side, m3);
            ages[s] = indices(side + "age", std::array<const char *, 2>{"ct", "size"});
        }
    }
};

inline const FieldGroups groups;

// Consecutive executions of one aggressor on one side, counted as one trade.
struct TradeGroup {
    double quantity = 0;
    double amount = 0;
};

struct FillRecord {
    size_t group;
    double price;
    double quantity;
    int side;
};

// Executions of one active order, for sweep statistics.
struct Segment {
    uint64_t id = 0;
    int side = -1;
    int64_t time = 0;
    double quantity = 0;
    double amount = 0;
    int count = 0;
    std::vector<double> prices;
};

// Consecutive segments on the same side.
struct Run {
    int side = -1;
    double quantity = 0;
    double amount = 0;
    int count = 0;
};

} // namespace feature::mbo::flow
