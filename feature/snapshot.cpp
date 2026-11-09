#include "../mbo/base/parquet_writer.hpp"
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdio>
#include <filesystem>
#include <memory>
#include <string>
#include <unordered_set>
#include <vector>
#include <wolverine/signal.hpp>
#include <wolverine/traits/cs_snapshot_traits.hpp>

namespace feature::snapshot {

using namespace cfi::wolverine;
inline constexpr int64_t second = 1000000000LL;
inline constexpr int64_t minute = 60 * second;
inline constexpr double nan = std::numeric_limits<double>::quiet_NaN();
inline constexpr std::array<const char *, 14> names = {
    "close_snap", "volhead_snap", "voltail_snap", "bv10s_snap", "av10s_snap",
    "bavgsz1_snap", "aavgsz1_snap", "bavgsz10_snap", "aavgsz10_snap",
    "bfilllvl50_snap", "bszcorr_snap", "bvhump_snap", "avhump_snap", "mid"
};

struct Accumulator {
    std::array<double, 14> sum{};
    std::array<int, 14> count{};
    int frames = 0;
    double volume = 0;
    double head = 0;
    double penultimate = 0;
    double last_volume = 0;
    double close = 0;
    double mid = nan;

    void add(int field, double value) {
        if (std::isnan(value)) return;
        sum[field] += value;
        ++count[field];
    }
};

class Signal {
public:
    void initialize(const Config *config) {
        output_dir_ = (*config)["output_dir"].as<std::string>();
        validation_symbols_ = (*config)["validation_symbols"].as<std::vector<std::string>>(std::vector<std::string>{});
        std::filesystem::create_directories(output_dir_);
    }

    void on_sod(const SodEvent *ev) {
        date_ = ev->date;
        selected_.clear();
        secids_.clear();
        const std::unordered_set<std::string> requested(validation_symbols_.begin(), validation_symbols_.end());
        for (uint16_t ins = 0; ins < ev->ins_nr; ++ins) {
            const auto *ms = ev->ms[ins];
            const std::string code(ms->instrument), exchange(ms->exchange);
            if (!requested.empty() && !requested.contains(code + "." + exchange)) continue;
            selected_.push_back(ins);
            secids_.push_back((exchange == "SH" ? 2000000 : 1000000) + std::stoi(code));
        }
        states_.assign(selected_.size(), {});
        columns_.assign(names.size() + 3, std::vector<double>(selected_.size()));
        std::fill(columns_[0].begin(), columns_[0].end(), date_);
        columns_[1] = secids_;
        std::vector<std::string> fields{"date", "secID", "timeTag"};
        for (auto name : names) fields.emplace_back(name);
        path_ = output_dir_ + "/" + std::to_string(date_) + ".parquet";
        writer_ = std::make_unique<::mbo::base::ParquetWriter>(path_ + ".partial", fields);
    }

    void on_snapshot(const CsSnapshotEvent *ev) {
        using F = CsSnapshotEvent::FldType;
        const auto *bp = CsSnapshotUtils::get_fld<F::bp>(ev);
        const auto *ap = CsSnapshotUtils::get_fld<F::ap>(ev);
        const auto *bv = CsSnapshotUtils::get_fld<F::bv>(ev);
        const auto *av = CsSnapshotUtils::get_fld<F::av>(ev);
        const auto *bc = CsSnapshotUtils::get_fld<F::bid_cnt>(ev);
        const auto *ac = CsSnapshotUtils::get_fld<F::ask_cnt>(ev);
        const auto *last = CsSnapshotUtils::get_fld<F::last_price>(ev);
        const auto *volume = CsSnapshotUtils::get_fld<F::volume>(ev);
        #pragma omp parallel for schedule(static)
        for (size_t k = 0; k < selected_.size(); ++k) {
            const auto ins = selected_[k];
            auto &s = states_[k];
            s.close = last[ins];
            const double q = volume[ins];
            s.volume += q;
            if (s.frames < 2) s.head += q;
            s.penultimate = s.last_volume;
            s.last_volume = q;
            ++s.frames;
            double bqty = 0, aqty = 0, bcount = 0, acount = 0;
            double szsum = 0, szsqsum = 0, weighted = 0;
            double level_sum = 0, level_sqsum = 0, level_count = 0;
            int bmax = 0, amax = 0;
            double left = 500000, fill = 0;
            for (int j = 0; j < 10; ++j) {
                bqty += bv[j][ins];
                aqty += av[j][ins];
                bcount += bc[j][ins];
                acount += ac[j][ins];
                if (bv[j][ins] > bv[bmax][ins]) bmax = j;
                if (av[j][ins] > av[amax][ins]) amax = j;
                if (bc[j][ins] > 0) {
                    const double size = double(bv[j][ins]) / bc[j][ins];
                    szsum += size;
                    szsqsum += size * size;
                    weighted += (j + 1) * size;
                    level_sum += j + 1;
                    level_sqsum += (j + 1) * (j + 1);
                    ++level_count;
                }
                const double amount = bp[j][ins] * bv[j][ins];
                const double part = std::clamp(left / amount, 0.0, 1.0);
                if (!std::isnan(part)) fill += part;
                left -= amount;
            }
            s.add(3, bqty);
            s.add(4, aqty);
            s.add(5, bc[0][ins] == 0 ? 0 : double(bv[0][ins]) / bc[0][ins]);
            s.add(6, ac[0][ins] == 0 ? 0 : double(av[0][ins]) / ac[0][ins]);
            s.add(7, bcount == 0 ? 0 : bqty / bcount);
            s.add(8, acount == 0 ? 0 : aqty / acount);
            if (bp[0][ins] < ap[0][ins]) s.add(9, fill);
            s.add(10, (level_count * weighted - level_sum * szsum) /
                std::sqrt((level_count * level_sqsum - level_sum * level_sum) *
                          (level_count * szsqsum - szsum * szsum)));
            s.add(11, bqty > 0 ? bmax + 1 : nan);
            s.add(12, aqty > 0 ? amax + 1 : nan);
            const bool bid_ok = std::isfinite(bp[0][ins]) && bp[0][ins] > 0;
            const bool ask_ok = std::isfinite(ap[0][ins]) && ap[0][ins] > 0;
            s.mid = bid_ok && ask_ok ? (bp[0][ins] + ap[0][ins]) / 2 : bid_ok ? bp[0][ins] : ask_ok ? ap[0][ins] : nan;
        }
        const auto t = ev->exchtime;
        int row = -1;
        if (t % minute == 0) {
            if (t >= 34200 * second && t <= 41400 * second) row = (t - 34200 * second) / minute;
            if (t > 46800 * second && t <= 53940 * second) row = 120 + (t - 46800 * second) / minute;
            if (t == 54060 * second) row = 240;
        }
        if (row < 0) return;
        const int tag = row == 240 ? 4821 : row <= 120 ? row * 20 : 2401 + (row - 120) * 20;
        std::fill(columns_[2].begin(), columns_[2].end(), tag);
        for (size_t k = 0; k < selected_.size(); ++k) {
            auto &s = states_[k];
            columns_[3][k] = s.close;
            columns_[4][k] = s.volume == 0 ? 0 : s.head / s.volume;
            columns_[5][k] = s.volume == 0 ? 0 : (s.penultimate + s.last_volume) / s.volume;
            for (int f = 3; f < 13; ++f) columns_[f + 3][k] = s.count[f] == 0 ? 0 : s.sum[f] / s.count[f];
            columns_[16][k] = s.mid;
            s = {};
        }
        writer_->append(columns_);
    }

    void on_eod(const EodEvent *) {
        writer_->close();
        writer_.reset();
        std::filesystem::rename(path_ + ".partial", path_);
        std::printf("feature.snapshot date=%u stocks=%zu\n", date_, selected_.size());
    }

private:
    uint32_t date_ = 0;
    std::string output_dir_, path_;
    std::vector<std::string> validation_symbols_;
    std::vector<uint16_t> selected_;
    std::vector<double> secids_;
    std::vector<Accumulator> states_;
    std::vector<std::vector<double>> columns_;
    std::unique_ptr<::mbo::base::ParquetWriter> writer_;
};
} // namespace feature::snapshot

extern "C" void on_create(void **ptr, cfi::wolverine::SignalOps *ops) {
    using namespace cfi::wolverine;
    using feature::snapshot::Signal;
    *ptr = new Signal;
    *ops = {};
    ops->initialize = [](void *p, const Config *c) { static_cast<Signal *>(p)->initialize(c); };
    ops->set_apis = [](void *, SignalApis) {};
    ops->on_sod = [](void *p, const SodEvent *e) { static_cast<Signal *>(p)->on_sod(e); };
    ops->on_eod = [](void *p, const EodEvent *e) { static_cast<Signal *>(p)->on_eod(e); };
    ops->on_cs_snapshot = [](void *p, const CsSnapshotEvent *e) { static_cast<Signal *>(p)->on_snapshot(e); };
    ops->on_destroy = [](void *p) { delete static_cast<Signal *>(p); };
}
