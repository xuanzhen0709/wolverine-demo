add_wolverine_library(
    NAME mbo
    USER feature
    TYPE signal
    SRCS main.cpp
    LIBS zstd
)

# Stocks are independent; the per-stock engine loop runs in parallel.
target_compile_options(wlsig-feature-mbo PRIVATE -fopenmp)
target_link_options(wlsig-feature-mbo PRIVATE -fopenmp)
