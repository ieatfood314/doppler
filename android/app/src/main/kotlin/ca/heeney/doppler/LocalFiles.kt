package ca.heeney.doppler

import android.Manifest
import android.content.ContentUris
import android.content.Context
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.MediaStore

/** The copies of the library already on the phone (Syncthing puts them there), found through
 * Android's media index and matched to the hub's track ids by the end of their path. */
object LocalFiles {
    val permission: String = if (Build.VERSION.SDK_INT >= 33) Manifest.permission.READ_MEDIA_AUDIO else Manifest.permission.READ_EXTERNAL_STORAGE

    fun allowed(context: Context) = context.checkSelfPermission(permission) == PackageManager.PERMISSION_GRANTED

    /** Null when the media index couldn't be read (it can fail while the system is short of memory),
     * so a failed look isn't taken for "nothing here". */
    fun find(context: Context, ids: Collection<String>): Map<String, Uri>? {
        if (!allowed(context) || ids.isEmpty()) return emptyMap()
        val columns = arrayOf(MediaStore.Audio.Media._ID, MediaStore.Audio.Media.RELATIVE_PATH, MediaStore.Audio.Media.DISPLAY_NAME)
        val collection = MediaStore.Audio.Media.getContentUri(MediaStore.VOLUME_EXTERNAL)
        return runCatching {
            val files = ArrayList<Pair<String, Uri>>()
            val cursor = context.contentResolver.query(collection, columns, null, null, null) ?: return null
            cursor.use { c ->
                while (c.moveToNext()) {
                    val name = c.getString(2) ?: continue
                    val path = (c.getString(1) ?: "").trimEnd('/') + "/" + name
                    files += path to ContentUris.withAppendedId(collection, c.getLong(0))
                }
            }
            matchLocalFiles(ids, files)
        }.getOrNull()
    }
}

/** Match media-index paths to library ids by the longest path suffix. A file gets a match only when its
 * most specific id is unambiguous, and an id gets a local copy only when exactly one file claims it. */
internal fun <T> matchLocalFiles(ids: Collection<String>, files: Collection<Pair<String, T>>): Map<String, T> {
    val byName = HashMap<String, MutableList<String>>()
    for (id in ids.distinct()) byName.getOrPut(id.substringAfterLast("/")) { ArrayList() }.add(id)
    val matches = ArrayList<Pair<String, T>>()
    for ((path, value) in files) {
        val candidates = byName[path.substringAfterLast("/")]?.filter { path == it || path.endsWith("/$it") } ?: continue
        val longest = candidates.maxOfOrNull { it.length } ?: continue
        val best = candidates.filter { it.length == longest }
        if (best.size == 1) matches += best.single() to value
    }
    val out = HashMap<String, T>()
    for ((id, values) in matches.groupBy({ it.first }, { it.second })) {
        if (values.size == 1) out[id] = values.single()
    }
    return out
}
