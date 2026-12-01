//
//  KMeansTests.swift
//  Grafluent
//
//  Spectral clustering's k-means, called directly: a cluster that the assignment leaves empty
//  takes a point, so every cluster is nonempty.
//

@testable import CommunityDetection
import Generators
import Testing

@Suite struct KMeansTests {
    @Test("_kMeans on identical points gives every cluster a point, though each assignment favours the first center")
    func identicalPointsFillEveryCluster() {
        // Four copies of one 2-dimensional point. Every seed lands on the same spot, so every point
        // is nearest (on a tie) to center 0 and the other clusters start empty; each must then take
        // a point from a cluster of two or more.
        let points: [Double] = [1, 2, 1, 2, 1, 2, 1, 2]
        var generator = Xoroshiro128Plus(seed: 7)
        let expected: Set<Int> = [0, 1, 2]

        let actual = _kMeans(points, count: 4, dimensions: 2, clusters: 3, runs: 1, using: &generator)

        #expect(Set(actual) == expected)
    }
}
