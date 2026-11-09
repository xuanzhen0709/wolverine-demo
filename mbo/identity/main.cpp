#include "features.hpp"
#include "../base/parquet_writer.hpp"

#include <filesystem>
#include <string_view>
#include <wolverine/signal.hpp>

namespace mbo::identity {

class Signal {
public:
    void initialize(const Config *config) {
        output_dir_ = (*config)["output_dir"].as<std::string>();
        std::filesystem::create_directories(output_dir_);
    }

    void on_sod(const SodEvent *ev) {
        date_ = ev->date;
        secids_.clear();
        std::vector<bool> shanghai;
        for (uint16_t ins = 0; ins < ev->ins_nr; ++ins) {
            const auto *ms = ev->ms[ins];
            const bool sh = std::string_view(ms->exchange) == "SH";
            secids_.push_back(std::stoi(ms->instrument) + (sh ? 2000000 : 1000000));
            shanghai.push_back(sh);
        }
        features_.start(date_, shanghai);
    }

    void on_cs_mbo(const CsMboEvent *ev) { features_.on_mbo(ev); }

    void on_eod(const EodEvent *) {
        const auto names = column_names();
        mbo::base::ParquetWriter writer(output_dir_ + "/" + std::to_string(date_) + ".parquet", names);
        std::vector<std::vector<double>> data(names.size(), std::vector<double>(secids_.size()));
        std::fill(data[0].begin(), data[0].end(), date_);
        data[1] = secids_;
        for (int row = 0; row < row_count; ++row) {
            std::fill(data[2].begin(), data[2].end(), time_tag(row));
            for (size_t ins = 0; ins < secids_.size(); ++ins) {
                const auto values = features_.result(row, ins);
                for (int col = 0; col < feature_count; ++col) data[col + 3][ins] = values[col];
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

} // namespace mbo::identity

extern "C" void on_create(void **ptr, cfi::wolverine::SignalOps *ops) {
    using namespace cfi::wolverine;
    using mbo::identity::Signal;
    *ptr = new Signal;
    *ops = {};
    ops->initialize = [](void *p, const Config *c) { static_cast<Signal *>(p)->initialize(c); };
    ops->set_apis = [](void *, SignalApis) {};
    ops->on_sod = [](void *p, const SodEvent *e) { static_cast<Signal *>(p)->on_sod(e); };
    ops->on_eod = [](void *p, const EodEvent *e) { static_cast<Signal *>(p)->on_eod(e); };
    ops->on_cs_mbo = [](void *p, const CsMboEvent *e) { static_cast<Signal *>(p)->on_cs_mbo(e); };
    ops->on_destroy = [](void *p) { delete static_cast<Signal *>(p); };
}
