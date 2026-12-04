#pragma once

#include "flow_fields.hpp"

#include <array>
#include <string>
#include <string_view>
#include <vector>

// Column layout of the daily parquet: date, secID, timeTag, then the six feature
// families in a fixed order. Each family keeps its own index helpers.
namespace feature::mbo {

// ---- algo: periodic cancellations and executions (54) ----
namespace algo {
inline constexpr int cancel_groups = 4;
inline constexpr int trade_groups = 5;
enum Group { Cancel1s, Cancel5s, Cancel3xs1min, Cancel3xsAll, Trade1s, Trade3s, Trade15s, Trade30sFirst, Trade60sFirst };
inline constexpr std::array<std::string_view, 9> group_names = {
    "algo_cancel_1s", "algo_cancel_5s", "algo_cancel_3xs_1min", "algo_cancel_3xs_all",
    "algo_trade_1s", "algo_trade_3s", "algo_trade_15s", "algo_trade_30s_first", "algo_trade_60s_first"
};
inline constexpr int feature_count = (cancel_groups + trade_groups) * 6;
inline constexpr int first_trade_column = cancel_groups * 6;
// measure: 0 vol, 1 amt, 2 cnt
inline constexpr int index(int group, int side, int measure) { return (group * 2 + side) * 3 + measure; }
} // namespace algo

// ---- auction: opening-auction leftovers and their later flows (27) ----
namespace auction {
enum Kind { Order, Cancel, Trade };
inline constexpr int feature_count = 27;
// side: 0 bid, 1 ask, 2 all; measure: 0 vol, 1 amt, 2 cnt
inline constexpr int index(int kind, int side, int measure) { return (kind * 3 + side) * 3 + measure; }
} // namespace auction

// ---- aggr: aggressor-order moments (24, former mbo/it) ----
namespace aggr {
enum Measure { VolSqSum, GapSum, GapSqSum, InvGapSum, InvGapSqSum, VolDivGapSum, VolMulGapSum, VolGapRatioSqSum, measure_count };
inline constexpr std::array<std::string_view, measure_count> measure_names = {
    "vol_sq_sum", "gap_sum", "gap_sq_sum", "inv_gap_sum", "inv_gap_sq_sum",
    "vol_div_gap_sum", "vol_mul_gap_sum", "vol_gap_ratio_sq_sum"
};
inline constexpr int feature_count = 3 * measure_count;
// side: 0 bid, 1 ask, 2 all
inline constexpr int index(int side, int measure) { return side * measure_count + measure; }
} // namespace aggr

// ---- idt: order identity classes (89, former mbo/identity_1) ----
namespace idt {
enum Cell { FitCmp, FitRnd, Sweep, PegCmp, PegRnd, AwayCmp, AwayRnd, cell_count };
inline constexpr int Replace = cell_count;
inline constexpr int group_count = cell_count + 1;
inline constexpr std::array<std::string_view, group_count> group_names = {
    "fitcmp", "fitrnd", "sweep", "pegcmp", "pegrnd", "awaycmp", "awayrnd", "replace"
};
inline constexpr std::array<std::string_view, 3> pair_names = {"cmp", "rnd", "sweep"};
inline constexpr int pair_offset = group_count * 2 * 2;        // 32
inline constexpr int amount_offset = pair_offset + 3 * 3;      // 41
inline constexpr int flow_offset = amount_offset + group_count * 2; // 57
inline constexpr int digit_offset = flow_offset + cell_count * 2 * 2; // 85
inline constexpr int feature_count = digit_offset + 2 * 2;     // 89
// side: 0 buy, 1 sell
inline constexpr int vol(int group, int side) { return (group * 2 + side) * 2; }
inline constexpr int cnt(int group, int side) { return (group * 2 + side) * 2 + 1; }
inline constexpr int pair(int buy_group, int sell_group) { return pair_offset + buy_group * 3 + sell_group; }
inline constexpr int amt(int group, int side) { return amount_offset + group * 2 + side; }
inline constexpr int sub_vol(int cell, int side) { return flow_offset + (cell * 2 + side) * 2; }
inline constexpr int cxl_vol(int cell, int side) { return flow_offset + (cell * 2 + side) * 2 + 1; }
// digit: 0 for price ending in 8, 1 for 4
inline constexpr int digit(int which, int side) { return digit_offset + which * 2 + side; }
} // namespace idt

// ---- micro: book-reconstruction features (128, former mbo/micro) ----
namespace micro {
enum Measure {
    // F1 order lifecycle exits
    PfCt, PfSize, PfAgeCt, PLegCt, PAgeCt, PAgeSize, CAgeCt, CAgeSize, CLongCt, CLongSize,
    PLongCt, PLongSize, PTtfCt, PTtf, CTchCt, CTchSize, CNfrCt, CNfrSize,
    // F2 queue position
    OJnCt, OJnSize, OJnQa, OJnQr, OBk1Ct, OBk1Size, OBk5Ct, OBk5Size, OBkTicks,
    CBstCt, CBstSize, CBstFr, CFrtCt, CFrtSize, CBstQr, CQMisCt, FrtAge, FrtSize,
    // F3 event-time reaction
    ORhCt, ORhSize, ORhLat, ORaCt, ORaSize, MkRsCt, MkRsSize, CRhCt, CRhSize, CRaCt, CRaSize,
    // F4 best-level dynamics
    LvTCt, LvCCt, LvTAge, LvCAge, LvNCt, V1Tw, C1Tw, V1S, C1S,
    // F5 aggressor urgency and residual
    TSlack, TSlackSize, MkCt, MkSize, MkFSize, MkResid,
    // diagnostics
    CMissCt,
    measure_count
};
inline constexpr std::array<std::string_view, measure_count> measure_names = {
    "pfct", "pfsize", "pfagect", "plegct", "pagect", "pagesize", "cagect", "cagesize", "clongct", "clongsize",
    "plongct", "plongsize", "pttfct", "pttf", "ctchct", "ctchsize", "cnfrct", "cnfrsize",
    "ojnct", "ojnsize", "ojnqa", "ojnqr", "obk1ct", "obk1size", "obk5ct", "obk5size", "obkticks",
    "cbstct", "cbstsize", "cbstfr", "cfrtct", "cfrtsize", "cbstqr", "cqmisct", "frtage", "frtsize",
    "orhct", "orhsize", "orhlat", "oract", "orasize", "mkrsct", "mkrssize", "crhct", "crhsize", "cract", "crasize",
    "lvtct", "lvcct", "lvtage", "lvcage", "lvnct", "v1tw", "c1tw", "v1s", "c1s",
    "tslack", "tslacksize", "mkct", "mksize", "mkfsize", "mkresid",
    "cmissct"
};
inline constexpr int TrWin = measure_count * 2;
inline constexpr int SprTw = TrWin + 1;
inline constexpr int feature_count = SprTw + 1;
inline constexpr int index(int measure, int side) { return measure * 2 + side; }
} // namespace micro

// ---- family offsets inside the feature block ----
inline constexpr int algo_offset = 0;
inline constexpr int auction_offset = algo_offset + algo::feature_count;
inline constexpr int aggr_offset = auction_offset + auction::feature_count;
inline constexpr int idt_offset = aggr_offset + aggr::feature_count;
inline constexpr int micro_offset = idt_offset + idt::feature_count;
inline constexpr int flow_offset = micro_offset + micro::feature_count;
inline constexpr int feature_count = flow_offset + flow::field_count;
static_assert(algo::feature_count == 54 && auction::feature_count == 27 && aggr::feature_count == 24);
static_assert(idt::feature_count == 89 && micro::feature_count == 128 && flow::field_count == 393);
static_assert(feature_count == 715);
inline constexpr int id_columns = 3;

inline std::vector<std::string> column_names() {
    std::vector<std::string> names{"date", "secID", "timeTag"};
    for (auto group : algo::group_names) {
        for (auto side : {"bid", "ask"}) {
            for (auto measure : {"vol", "amt", "cnt"}) {
                names.push_back(std::string(group) + "_" + side + "_" + measure);
            }
        }
    }
    for (auto kind : {"order", "cancel", "trade"}) {
        for (auto side : {"bid", "ask", "all"}) {
            for (auto measure : {"vol", "amt", "cnt"}) {
                names.push_back(std::string("auction_") + kind + "_" + side + "_" + measure);
            }
        }
    }
    for (auto side : {"bid", "ask", "all"}) {
        for (auto measure : aggr::measure_names) {
            names.push_back(std::string("aggr_") + side + "_" + std::string(measure));
        }
    }
    for (auto group : idt::group_names) {
        for (auto side : {"buy", "sell"}) {
            for (auto measure : {"vol", "cnt"}) {
                names.push_back(std::string("idt_") + std::string(group) + "_" + side + "_" + measure);
            }
        }
    }
    for (auto buy : idt::pair_names) {
        for (auto sell : idt::pair_names) {
            names.push_back(std::string("idt_pair_") + std::string(buy) + "_" + std::string(sell) + "_vol");
        }
    }
    for (auto group : idt::group_names) {
        for (auto side : {"buy", "sell"}) {
            names.push_back(std::string("idt_") + std::string(group) + "_" + side + "_amt");
        }
    }
    for (int cell = 0; cell < idt::cell_count; ++cell) {
        for (auto side : {"buy", "sell"}) {
            for (auto measure : {"sub_vol", "cxl_vol"}) {
                names.push_back(std::string("idt_") + std::string(idt::group_names[cell]) + "_" + side + "_" + measure);
            }
        }
    }
    for (auto digit : {"8", "4"}) {
        for (auto side : {"buy", "sell"}) {
            names.push_back(std::string("idt_dig") + digit + "_" + side + "_cnt");
        }
    }
    for (int m = 0; m < micro::measure_count; ++m) {
        const bool trade = m == micro::TSlack || m == micro::TSlackSize;
        names.push_back(std::string("b") + std::string(micro::measure_names[m]));
        names.push_back(std::string(trade ? "s" : "a") + std::string(micro::measure_names[m]));
    }
    names.push_back("trwin");
    names.push_back("sprtw");
    for (auto name : flow::field_names) names.emplace_back(name);
    return names;
}

} // namespace feature::mbo
