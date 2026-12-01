//
//  ParallelSharesTests.swift
//  Grafluent
//
//  The task group's shares are summed in share order, whatever order they finish in, so the same
//  input gives the same floating-point sum. Needs threads, so not on WASI.
//

#if !os(WASI)
@testable import ParallelCentrality
import Synchronization
import Testing

@Suite(.timeLimit(.minutes(1)))
struct ParallelSharesTests {
    @Test("_sumOverShares adds the shares in share order when the middle share finishes last")
    func sharesSummedInShareOrder() async {
        // Shares 0, 1 and 2 hold 1e17, 1 and −1e17 at vertex 0. Share 1 returns only once the other
        // two have, so it finishes last (it spins on a cooperative thread, so the pool needs two).
        // In share order 1e17 + 1 rounds back to 1e17 (the spacing there is 16) and the sum is 0;
        // in finishing order 1e17 − 1e17 + 1 is 1.
        final class Finished: Sendable {
            let count = Atomic<Int>(0)
        }
        let finished = Finished()
        let values: [Double] = [1e17, 1, -1e17]
        let expected: [Double] = [0, 0, 0]

        let actual = await _sumOverShares(count: 3, tasks: 3) { sources in
            let share = sources[0]
            if share == 1 {
                while finished.count.load(ordering: .acquiring) < 2 {}
            } else {
                finished.count.add(1, ordering: .releasing)
            }
            return [values[share], 0, 0]
        }

        #expect(actual == expected)
    }
}
#endif
