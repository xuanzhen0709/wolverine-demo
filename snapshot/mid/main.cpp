#include "features.hpp"
#include "../../mbo/base/parquet_writer.hpp"

#include <algorithm>
#include <filesystem>
#include <string>
#include <string_view>
#include <wolverine/signal.hpp>

namespace snapshot::mid {

class Signal {
public:
    void initialize(const Config *config) {
        output_dir_ = (*config)["output_dir"].as<std::string>();
        std::filesystem::create_directories(output_dir_);
    }

    void on_sod(const SodEvent *ev) {
        date_ = ev->date;
        secids_.clear();
        for (uint16_t ins = 0; ins < ev->ins_nr; ++ins) {
            const auto *ms = ev->ms[ins];
            const bool sh = std::string_view(ms->exchange) == "SH";
            const int code = std::stoi(ms->instrument);
            secids_.push_back((sh ? 2000000 : 1000000) + code);
        }
        features_.start(secids_.size());
    }

    void on_cs_snapshot(const CsSnapshotEvent *ev) { features_.on_snapshot(ev); }

    void on_eod(const EodEvent *) {
        // Reuse base's DOUBLE/ZSTD writer and time-major row groups.
        mbo::base::ParquetWriter writer(
            output_dir_ + "/" + std::to_string(date_) + ".parquet",
            {"date", "secID", "timeTag", "mid"});
        std::vector<std::vector<double>> data(4, std::vector<double>(secids_.size()));
        std::fill(data[0].begin(), data[0].end(), date_);
        data[1] = secids_;
        for (int row = 0; row < row_count; ++row) {
            std::fill(data[2].begin(), data[2].end(), time_tag(row));
            for (size_t ins = 0; ins < secids_.size(); ++ins) {
                data[3][ins] = features_.result(row, ins);
            }
            writer.append(data);
        }
        writer.close();
    }

private:
    uint32_t date_ = 0;
    std::string output_dir_;
    std::vector<double> secids_;
    Features features_;
};

} // namespace snapshot::mid

extern "C" void on_create(void **ptr, cfi::wolverine::SignalOps *ops) {
    using namespace cfi::wolverine;
    using snapshot::mid::Signal;
    *ptr = new Signal;
    *ops = {};
    ops->initialize = [](void *p, const Config *c) { static_cast<Signal *>(p)->initialize(c); };
    ops->set_apis = [](void *, SignalApis) {};
    ops->on_sod = [](void *p, const SodEvent *e) { static_cast<Signal *>(p)->on_sod(e); };
    ops->on_eod = [](void *p, const EodEvent *e) { static_cast<Signal *>(p)->on_eod(e); };
    ops->on_cs_snapshot = [](void *p, const CsSnapshotEvent *e) {
        static_cast<Signal *>(p)->on_cs_snapshot(e);
    };
    ops->on_destroy = [](void *p) { delete static_cast<Signal *>(p); };
}
