# PumpSteer 3.3.0-beta.4 development candidate

[Compare with beta.3](https://github.com/TheLordVader/PumpSteer/compare/01775097013e20f5893d3e0bce0bda1e64e229bc...dev/upstream-sensor-contracts) · [Upstream reference](https://github.com/JohanAlvedal/PumpSteer/tree/b8d013fd18b0226c2d7717f2450bcad308d9abf8)

The panel and control loop share the mapping between each indoor sensor and its weight. Setup and options check the domain and metadata of selected sources. Editing unrelated settings preserves existing selections. No settings migration, new entities or panel layout changes are required.

## Review offline

- Run the configuration flow and temperature composition tests. Check invalid units, non-finite readings, restored states, pending price lists and a primary outdoor sensor covered by a reporting backup.
- Compare weighted indoor readings and source attributes with upstream for one to three sensors, including dropout and recovery. The fork retains Celsius or undeclared units, source age checks and outdoor failover.
- Run the Python and panel suites and compare Base replay traces with beta.3. The project reference for Base is upstream v2.3.0.

Price metadata cannot guarantee a complete forecast. Runtime safety checks remain in force. Offline checks do not verify physical output or enable any control feature.
