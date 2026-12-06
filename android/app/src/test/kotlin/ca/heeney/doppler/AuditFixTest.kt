package ca.heeney.doppler

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class AuditFixTest {
    @Test fun speakerConsentExpiresAndPauseDoesNotRenewIt() {
        val consent = SpeakerConsent(graceMs = 600_000L)
        consent.confirm(now = 1_000L)
        assertTrue(consent.allows(onPhone = true, playing = false, now = 600_999L))
        consent.pause()
        assertEquals(601_000L, consent.allowedUntil)
        assertFalse(consent.allows(onPhone = true, playing = false, now = 601_000L))
        assertTrue(consent.allows(onPhone = true, playing = true, now = 601_000L))
        consent.reset()
        assertFalse(consent.allows(onPhone = true, playing = false, now = 1_000L))
        assertTrue(consent.allows(onPhone = false, playing = false, now = 1_000L))
    }

    @Test fun nestedLocalPathsChooseTheirOwnRecordings() {
        val ids = listOf("live/song.flac", "archive/live/song.flac")
        val files = listOf(
            "Music/live/song.flac" to 1L,
            "Music/archive/live/song.flac" to 2L,
        )
        assertEquals(mapOf("live/song.flac" to 1L, "archive/live/song.flac" to 2L), matchLocalFiles(ids, files))
        assertEquals(mapOf("live/song.flac" to 1L, "archive/live/song.flac" to 2L), matchLocalFiles(ids, files.reversed()))
    }

    @Test fun ambiguousLocalCopiesAreNotChosenArbitrarily() {
        val files = listOf("Music/live/song.flac" to 1L, "Music/archive/live/song.flac" to 2L)
        assertEquals(emptyMap<String, Long>(), matchLocalFiles(listOf("live/song.flac"), files))
    }

    @Test fun leavingPreservesAnUnsentClaimTimestamp() {
        val waiting = true to 1_234L
        assertEquals(waiting, queuedReport(waiting, claim = false, now = 9_999L))
        assertEquals(false to 9_999L, queuedReport(null, claim = false, now = 9_999L))
        assertEquals(true to 9_999L, queuedReport(waiting, claim = true, now = 9_999L))
    }

    @Test fun mobileTransfersCannotExceedTheirRemainingBudget() {
        assertEquals(37, budgetedChunk(remaining = 37, wanted = 8_192))
        assertEquals(0, budgetedChunk(remaining = 0, wanted = 8_192))
        assertEquals(8_192, budgetedChunk(remaining = 9_000_000, wanted = 50_000))

        var remaining = 20_000L
        var transferred = 0
        while (transferred < 100_000) {
            val n = budgetedChunk(remaining, wanted = 100_000 - transferred)
            if (n == 0) break
            transferred += n
            remaining -= n
        }
        assertEquals(20_000, transferred)
        assertEquals(0L, remaining)
    }

    @Test fun progressMeterLatchesMobileAcrossRouteChanges() {
        val ledger = MeterLedger()
        ledger.meter.start(false)
        assertEquals(500, ledger.meter.chunk(false, 500))
        assertTrue(ledger.overhead.isEmpty())

        // Losing Wi-Fi lazily reserves the overhead and the first metered write.
        assertEquals(800, ledger.meter.chunk(true, 800))
        assertEquals(listOf(1_500L), ledger.overhead)
        assertEquals(listOf(800), ledger.chunks)

        // A cellular socket stays cellular even when another network becomes available.
        assertEquals(8_192, ledger.meter.chunk(false, 8_192))
        ledger.meter.read(8_192, 100)
        assertEquals(listOf(800, 8_192), ledger.chunks)

        // Further route notifications neither stop metering nor reserve the overhead again.
        assertEquals(600, ledger.meter.chunk(true, 600))
        ledger.meter.read(600, 200)   // releases the 400 unused by the short read
        ledger.meter.finish(ledger::finish)
        assertEquals(listOf(1_500L), ledger.overhead)
        assertEquals(listOf(2_600L to 2_600L), ledger.finishes)
        assertEquals(0L, ledger.reserved)
        assertEquals(20_000L, ledger.remaining)
    }

    @Test fun progressMeterKeepsMeteringWhenWifiReturns() {
        val ledger = MeterLedger()
        ledger.meter.start(true)
        assertEquals(100, ledger.meter.chunk(true, 100))

        assertEquals(8_192, ledger.meter.chunk(false, 8_192))
        assertEquals(listOf(100, 8_192), ledger.chunks)
        ledger.meter.read(8_192, 100)
        assertEquals(1_700L, ledger.reserved)
        ledger.meter.finish(ledger::finish)
        assertEquals(listOf(1_700L to 1_700L), ledger.finishes)
        assertEquals(0L, ledger.reserved)
    }

    @Test fun progressMeterFinishReleasesAnInterruptedChunk() {
        val ledger = MeterLedger()
        ledger.meter.start(false)
        assertEquals(800, ledger.meter.chunk(true, 800))
        // The write throws before it can report a byte count. Its whole reservation is still charged.
        ledger.meter.finish(ledger::finish)
        assertEquals(listOf(2_300L to 2_300L), ledger.finishes)
        assertEquals(0L, ledger.reserved)
        assertEquals(20_000L, ledger.remaining)
    }

    @Test fun concurrentMetersChargeOnlyTheirOwnRequestBytes() {
        val shared = SharedBudget()
        fun meter() = ProgressMeter(1_500L, shared::reserveOverhead, shared::reserveChunk, shared::release)
        val first = meter()
        val second = meter()
        first.start(true)
        second.start(true)
        assertEquals(500, first.chunk(true, 500))
        assertEquals(700, second.chunk(true, 700))

        // Wi-Fi returning does not change the first socket's route or move bytes between ledgers.
        assertEquals(300, first.chunk(false, 300))
        first.finish(shared::finish)
        assertEquals(listOf(2_300L), shared.charges)
        assertEquals(2_300L, shared.used)
        assertEquals(2_200L, shared.reserved)   // the second request is still entirely reserved

        second.finish(shared::finish)
        assertEquals(listOf(2_300L, 2_200L), shared.charges)
        assertEquals(4_500L, shared.used)
        assertEquals(0L, shared.reserved)
        assertEquals(15_500L, shared.remaining())
    }

    private class MeterLedger {
        var remaining = 20_000L
        var reserved = 0L
        val overhead = ArrayList<Long>()
        val chunks = ArrayList<Int>()
        val finishes = ArrayList<Pair<Long, Long>>()
        val meter = ProgressMeter(1_500L, this::reserveOverhead, this::reserveChunk, this::release)

        private fun reserveOverhead(bytes: Long): Boolean {
            if (remaining < bytes) return false
            remaining -= bytes
            reserved += bytes
            overhead += bytes
            return true
        }

        private fun reserveChunk(wanted: Int): Int {
            val n = budgetedChunk(remaining, wanted)
            remaining -= n
            reserved += n
            if (n > 0) chunks += n
            return n
        }

        private fun release(bytes: Long) {
            remaining += bytes
            reserved -= bytes
        }

        fun finish(bytes: Long, estimate: Long) {
            finishes += bytes to estimate
            release(bytes)
        }
    }

    /** The monthly store and shared reservations, with no aggregate traffic counter involved. */
    private class SharedBudget {
        var used = 0L
        var reserved = 0L
        val charges = ArrayList<Long>()

        fun remaining() = 20_000L - used - reserved

        fun reserveOverhead(bytes: Long): Boolean {
            if (remaining() < bytes) return false
            reserved += bytes
            return true
        }

        fun reserveChunk(wanted: Int): Int {
            val n = budgetedChunk(remaining(), wanted)
            reserved += n
            return n
        }

        fun release(bytes: Long) {
            reserved -= bytes
        }

        fun finish(bytes: Long, estimate: Long) {
            release(bytes)
            used += estimate
            charges += estimate
        }
    }
}
