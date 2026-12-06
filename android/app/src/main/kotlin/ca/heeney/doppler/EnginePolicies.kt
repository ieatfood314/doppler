package ca.heeney.doppler

/** The phone-speaker decision, kept apart from Android's audio APIs so its timing can be tested. */
internal class SpeakerConsent(private val graceMs: Long) {
    var allowedUntil = 0L
        private set

    fun confirm(now: Long) {
        allowedUntil = now + graceMs
    }

    fun reset() {
        allowedUntil = 0
    }

    /** Pausing does not confirm the speaker again or move the original deadline. */
    fun pause() = Unit

    fun allows(onPhone: Boolean, playing: Boolean, now: Long): Boolean =
        !onPhone || playing || now < allowedUntil
}

/** Combine a new report with one still waiting to be sent. */
internal fun queuedReport(waiting: Pair<Boolean, Long>?, claim: Boolean, now: Long): Pair<Boolean, Long> {
    // A claim still waiting to go keeps the time it was made, so a newer press elsewhere still beats it.
    val at = if (!claim && waiting?.first == true) waiting.second else now
    return (claim || waiting?.first == true) to at
}
