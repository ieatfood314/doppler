package ca.heeney.doppler

/** Size of the next mobile-data read or write, bounded by both the chunk size and remaining budget. */
internal fun budgetedChunk(remaining: Long, wanted: Int, maxChunk: Int = 8192): Int {
    if (remaining <= 0 || wanted <= 0 || maxChunk <= 0) return 0
    return minOf(remaining, wanted.toLong(), maxChunk.toLong()).toInt()
}

/** Reservation and accounting state for one hub request. Network calls are supplied by Net in the app and
 * by a small ledger in tests, so route transitions don't need Android's connectivity framework. */
internal class ProgressMeter(
    private val overhead: Long,
    private val reserveOverhead: (Long) -> Boolean,
    private val reserveChunk: (Int) -> Int,
    private val release: (Long) -> Unit,
) {
    private var onMobile = false
    private var overheadReserved = false
    private var reserved = 0L

    val metered: Boolean get() = onMobile

    fun start(metered: Boolean) {
        // A socket cannot move from cellular to Wi-Fi. Once this request uses mobile data, every
        // later chunk on it is metered even if the device's preferred network changes.
        onMobile = onMobile || metered
        if (onMobile && !overheadReserved) {
            if (!reserveOverhead(overhead)) throw NotOnWifi("this month's mobile data is used up")
            overheadReserved = true
            reserved += overhead
        }
    }

    /** Size of the next I/O. Unmetered I/O needs no reservation; metered I/O must have one. */
    fun chunk(metered: Boolean, wanted: Int): Int {
        start(metered)
        if (!onMobile) return wanted
        val n = reserveChunk(wanted)
        if (n == 0) throw NotOnWifi("this month's mobile data is used up")
        reserved += n
        return n
    }

    fun read(wanted: Int, bytes: Int) {
        if (!onMobile) return
        val unused = wanted - maxOf(bytes, 0)
        if (unused > 0) {
            release(unused.toLong())
            reserved -= unused
        }
    }

    /** No-op for a request that never used mobile data. Otherwise release and charge every reservation. */
    fun finish(finish: (Long, Long) -> Unit) {
        if (!overheadReserved) return
        // Reservations cover complete writes and actual read lengths, plus an interrupted chunk.
        // Charging that same request-local value cannot double-count another request or Wi-Fi traffic.
        finish(reserved, reserved)
    }
}
