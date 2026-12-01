# ParallelCentrality test suite

`ParallelCentrality` adds async spellings of `Centrality`'s betweenness, closeness and harmonic
centrality whose searches are shared among the tasks of a task group:
`betweennessCentrality(parallelism:normalized:endpoints:)`, its weighted form,
`closenessCentrality(parallelism:wfImproved:)` and `harmonicCentrality(parallelism:)` on `Graph`
and `DirectedGraph`, with `defaultParallelism` the processors online. The tests compare every
parallel measure with the sequential one on hand-worked and random graphs over several
representations, at one task, a few, and more tasks than vertices; closeness and harmonic agree
exactly and betweenness to rounding. `ParallelSharesTests.swift` makes the middle of three shares
finish last and checks that the shares are still summed in share order, so the same input gives
the same floating-point sum; it calls the internal `_sumOverShares` through `@testable import`
and, needing threads, is left out on WASI. `Performance/` bounds the parallel measure's time
against the sequential one. Each test is self-contained.
