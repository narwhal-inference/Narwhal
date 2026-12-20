**SSH GPU detection before image pull:** For TTFT-targeted fleets, `narwhal deploy` uses `nvidia-smi` on SSH hosts without the release image instead of falling back to 100 TFLOPS.
