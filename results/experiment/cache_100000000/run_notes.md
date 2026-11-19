An auxiliary post-run `vm_stat` check on this host reported about 1.78 GiB of
swap in use. The benchmark does not capture swap activity during each query, so
this observation is context for the 100M-key latency outlier, not proof that
swapping caused it. Do not attribute the latency increase to cache behavior
without additional measurements.
