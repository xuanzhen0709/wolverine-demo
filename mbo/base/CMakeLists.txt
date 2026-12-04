add_wolverine_library(
    NAME base
    USER mbo
    TYPE signal
    SRCS main.cpp
    LIBS zstd
)

# Stocks are independent; the per-stock frame loop runs in parallel.
target_compile_options(wlsig-mbo-base PRIVATE -fopenmp)
target_link_options(wlsig-mbo-base PRIVATE -fopenmp)
