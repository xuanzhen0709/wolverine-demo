// mbo/trade_imbalance —— 最小因子模板：主买 / 主卖成交的不平衡。口径见 README.md。

#include <wolverine/common.hpp>
#include <wolverine/config.hpp>
#include <wolverine/event.hpp>
#include <wolverine/event_traits.hpp>
#include <wolverine/fmt/core.h>
#include <wolverine/fmt/format.h>
#include <wolverine/logging.hpp>
#include <wolverine/marketdata.hpp>
#include <wolverine/signal.hpp>
#include <wolverine/utils/time.hpp>

#include <algorithm>
#include <cstdint>
#include <cstdio>
#include <filesystem>
#include <limits>
#include <string>
#include <vector>

using namespace cfi::wolverine;

namespace mbo {
namespace trade_imbalance {

static constexpr double kNaN = std::numeric_limits<double>::quiet_NaN();

static constexpr int kSideNr = 2;  // 0 = 主买, 1 = 主卖

// 0 = 金额口径, 1 = 笔数口径
static constexpr int kFacNr = 2;

static std::string fac_name(int f)
{
  static constexpr const char *kName[kFacNr] = {"trade_imb_amt",
                                                "trade_imb_cnt"};
  return kName[f];
}

// 窗口 k 覆盖帧时间落在 (hi[k-1], hi[k]] 的帧；输出时刻与右边界刻意错开
static constexpr int kWinCnt = 9;
static constexpr int kWinHiHHMMSS[kWinCnt] = {93000,  100000, 103000,
                                              110000, 113000, 133000,
                                              140000, 143000, 145700};
static constexpr int kEmitHHMMSS[kWinCnt] = {93000,  100000, 103000,
                                             110000, 130000, 133000,
                                             140000, 143000, 145700};

// 第 1 行是开盘集合竞价：整段不累加，累加器保持 0，compute() 自然给出 NaN。
// 集合竞价按单一价格集中撮合，没有主动 / 被动之分，"主动方" 退化成 "order_id 更大
// 的那一腿"，量的是到达先后而不是主动买卖；且该段主动腿 id 会逆序，下面按
// "连续相同 id 即一组" 的归并在这里不成立。
static inline bool is_auction_win(int w) { return w == 0; }

static inline int side_idx(Side s)
{
  if (s == Side::BID) return 0;
  if (s == Side::ASK) return 1;
  return -1;
}

// 累加器，每窗口重置
struct Ins {
  double amt[kSideNr] = {0, 0};   // Σ qty × price
  int64_t cnt[kSideNr] = {0, 0};  // 主动单笔数（已归并成交腿）

  void clear_window() { *this = Ins{}; }
};

class Signal {
public:
  Signal() {}
  ~Signal() { close_outputs(); }

  void initialize(const Config *root);
  void set_apis(SignalApis apis) { apis_ = apis; }
  void on_sod(const SodEvent *ev);
  void on_eod(const EodEvent *ev);
  void on_cs_mbo(const CsMboEvent *ev);

private:
  void open_outputs(uint32_t date);
  void close_outputs();
  void flush_window(int w);
  static void compute(const Ins &a, double out[kFacNr]);

  SignalApis apis_ = {nullptr};
  std::string output_dir_ = "output/trade_imbalance";

  uint16_t ins_nr_ = 0;
  std::vector<std::string> symbols_;
  std::vector<Ins> ins_;
  int cur_ = 0;                      // 当前窗口下标
  int64_t win_hi_[kWinCnt] = {0};    // 窗口右边界（当日纳秒）
  int64_t emit_ex_[kWinCnt] = {0};   // 各行的输出 exchtime
  uint64_t emit_lt_[kWinCnt] = {0};  // 各行的输出 localtime
  uint64_t last_lt_ = 0;

  // 每个因子一个文件，全天攒在 buf_ 里，close_outputs() 时一次落盘
  std::FILE *fp_[kFacNr] = {nullptr};
  std::string buf_[kFacNr];
};

void Signal::initialize(const Config *root)
{
  output_dir_ = (*root)["output_dir"].as<std::string>(output_dir_);

  for (int w = 0; w < kWinCnt; ++w) {
    win_hi_[w] = time::hhmmss_to_exchtime(kWinHiHHMMSS[w]);
  }
}

// 输出格式与框架 csv sink 一致：表头 exchtime,localtime,<当日全部标的>，
// 落到 <output_dir>/<因子名>/<date>/<因子名>-<date>.csv
void Signal::open_outputs(uint32_t date)
{
  std::string head = "exchtime,localtime";
  for (const auto &s : symbols_) {
    head += ',';
    head += s;
  }
  head += '\n';

  for (int f = 0; f < kFacNr; ++f) {
    const auto name = fac_name(f);
    const auto dir =
        std::filesystem::path(output_dir_) / name / std::to_string(date);
    std::error_code ec;
    std::filesystem::create_directories(dir, ec);
    if (ec) {
      wllog_fatal("trade_imbalance: cannot create dir {}: {}\n", dir.string(),
                  ec.message());
    }
    const auto path = dir / fmt::format("{}-{}.csv", name, date);
    fp_[f] = std::fopen(path.c_str(), "wb");
    if (fp_[f] == nullptr) {
      wllog_fatal("trade_imbalance: cannot open {}\n", path.string());
    }
    buf_[f] = head;
  }
}

void Signal::close_outputs()
{
  for (int f = 0; f < kFacNr; ++f) {
    if (fp_[f] == nullptr) continue;
    if (!buf_[f].empty()) {
      std::fwrite(buf_[f].data(), 1, buf_[f].size(), fp_[f]);
      buf_[f].clear();
    }
    std::fclose(fp_[f]);
    fp_[f] = nullptr;
  }
}

void Signal::on_sod(const SodEvent *ev)
{
  close_outputs();  // 上一天没走到 on_eod 时兜底

  ins_nr_ = ev->ins_nr;
  cur_ = 0;
  last_lt_ = 0;

  // ins_idx 跨日不稳定，每天重建
  symbols_.assign(ins_nr_, {});
  for (uint16_t i = 0; i < ins_nr_; ++i) {
    const auto *ms = ev->ms[i];
    std::string ins{ms->instrument, sizeof(ms->instrument)};
    ins.erase(std::find(ins.begin(), ins.end(), '\0'), ins.end());
    std::string exch{ms->exchange, sizeof(ms->exchange)};
    exch.erase(std::find(exch.begin(), exch.end(), '\0'), exch.end());
    symbols_[i] = ins + "." + exch;
  }

  ins_.clear();
  ins_.resize(ins_nr_);

  for (int w = 0; w < kWinCnt; ++w) {
    emit_ex_[w] = time::hhmmss_to_exchtime(kEmitHHMMSS[w]);
    emit_lt_[w] = 0;
  }

  open_outputs(ev->date);
}

// (主买 − 主卖) / (主买 + 主卖) ∈ [-1, 1]；本窗口两侧都无成交时 0/0 → NaN
void Signal::compute(const Ins &a, double out[kFacNr])
{
  const double amt_sum = a.amt[0] + a.amt[1];
  out[0] = amt_sum > 0 ? (a.amt[0] - a.amt[1]) / amt_sum : kNaN;

  const int64_t cnt_sum = a.cnt[0] + a.cnt[1];
  out[1] = cnt_sum > 0 ? static_cast<double>(a.cnt[0] - a.cnt[1]) /
                             static_cast<double>(cnt_sum)
                       : kNaN;
}

void Signal::flush_window(int w)
{
  const int64_t ex = emit_ex_[w];
  const uint64_t lt = emit_lt_[w] != 0 ? emit_lt_[w] : last_lt_;

  for (int f = 0; f < kFacNr; ++f) {
    fmt::format_to(std::back_inserter(buf_[f]), "{},{}", ex, lt);
  }

  double out[kFacNr];
  for (uint16_t k = 0; k < ins_nr_; ++k) {
    compute(ins_[k], out);
    for (int f = 0; f < kFacNr; ++f) {
      fmt::format_to(std::back_inserter(buf_[f]), ",{}", out[f]);
    }
    ins_[k].clear_window();
  }

  for (int f = 0; f < kFacNr; ++f) buf_[f] += '\n';
}

void Signal::on_cs_mbo(const CsMboEvent *ev)
{
  const int64_t t = ev->exchtime;
  last_lt_ = ev->localtime;

  // 必须在推进窗口之前：第 5 行的输出时刻 13:00:00 正是触发它结算的那一帧
  for (int w = 0; w < kWinCnt; ++w) {
    if (emit_lt_[w] == 0 && t == emit_ex_[w]) emit_lt_[w] = ev->localtime;
  }
  // 先结算再累加：本帧数据属于下一个窗口，不会有未来信息漏进来
  while (cur_ < kWinCnt && t > win_hi_[cur_]) {
    flush_window(cur_);
    ++cur_;
  }
  if (cur_ >= kWinCnt || is_auction_win(cur_)) return;

  using TF = CsMboEvent::TradeFldType;

  const auto *t_cnt = CsMboUtils::get_fld<TF::Cnt>(ev);
  const auto *t_px = CsMboUtils::get_fld<TF::Price>(ev);
  const auto *t_qty = CsMboUtils::get_fld<TF::Qty>(ev);
  const auto *t_side = CsMboUtils::get_fld<TF::Side>(ev);
  const auto *t_bid_id = CsMboUtils::get_fld<TF::BidId>(ev);
  const auto *t_ask_id = CsMboUtils::get_fld<TF::AskId>(ev);

  const uint16_t n = std::min<uint16_t>(ev->ins_nr, ins_nr_);
  for (uint16_t k = 0; k < n; ++k) {
    Ins &a = ins_[k];

    const uint32_t tn = t_cnt[k];
    uint64_t prev_id = 0;
    bool has_prev = false;
    for (uint32_t j = 0; j < tn; ++j) {
      const int s = side_idx(t_side[k][j]);
      if (s < 0) continue;

      // 金额按成交腿累加：一腿一次撮合，qty(股) × price(元) = 元
      a.amt[s] += static_cast<double>(t_qty[k][j]) * t_px[k][j];

      // 笔数按主动单累加：一个主动单扫多档会拆成多腿，用主动腿
      // order_id = max(bid_id, ask_id) 归并，连续相同 id 即一组
      const uint64_t id = std::max<uint64_t>(t_bid_id[k][j], t_ask_id[k][j]);
      if (has_prev && id == prev_id) continue;
      prev_id = id;
      has_prev = true;
      ++a.cnt[s];
    }
  }
}

void Signal::on_eod(const EodEvent *ev)
{
  // 14:57:00 之后没有帧时，最后一个窗口在这里补发
  while (cur_ < kWinCnt) {
    flush_window(cur_);
    ++cur_;
  }
  close_outputs();
}

} // namespace trade_imbalance
} // namespace mbo

using mbo::trade_imbalance::Signal;

C_DECLARATION_BEGIN;

static const SignalOps my_ops = {
    .initialize = [](void *hdl, const Config *root) -> void {
      reinterpret_cast<Signal *>(hdl)->initialize(root);
    },

    .set_apis = [](void *hdl, SignalApis apis) -> void {
      reinterpret_cast<Signal *>(hdl)->set_apis(apis);
    },

    .on_sod = [](void *hdl, const SodEvent *ev) -> void {
      reinterpret_cast<Signal *>(hdl)->on_sod(ev);
    },

    .on_eod = [](void *hdl, const EodEvent *ev) -> void {
      reinterpret_cast<Signal *>(hdl)->on_eod(ev);
    },

    .on_cs_mbo = [](void *hdl, const CsMboEvent *ev) -> void {
      reinterpret_cast<Signal *>(hdl)->on_cs_mbo(ev);
    },

    .on_destroy = [](void *hdl) -> void {
      delete reinterpret_cast<Signal *>(hdl);
    },
};

void on_create(void **ptr, SignalOps *ops)
{
  *ptr = new Signal{};
  *ops = my_ops;
}

C_DECLARATION_END;
