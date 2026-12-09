package com.fahadali.oneos.core.safety

import com.fahadali.oneos.core.model.InstalldDerivation
import com.fahadali.oneos.core.model.InstalldMethod
import java.io.File
import java.util.zip.ZipFile

/**
 * One UI's installd interface from its own framework dex files: the port of
 * `scripts/host-installd-table.sh` described in docs/app/DESIGN.md section 6.4.
 * Read-only (nothing is written). The dex bytes are parsed by the minimal
 * self-contained reader at the bottom of this file (rewrite 10: no dexlib2,
 * no Guava on the phone): it extracts only [STUB]'s `TRANSACTION_*` int
 * constants and [PROXY]'s method signatures, and rejects anything that is
 * not a well-formed-enough dex instead of guessing.
 *
 * - Codes: the `static final int TRANSACTION_<name>` values of
 *   `android.os.IInstalld$Stub`.
 * - Signatures: `(<params>)<return>` of the same-named method of
 *   `IInstalld$Stub$Proxy`. A name that appears twice is refused (AIDL has no
 *   overloads, so it would not be the AIDL class); names the proxy lacks are
 *   left out, like the script's `-`.
 * - Which class counts: the first input in class-loader order that defines
 *   it. A later definition with a different table makes the result ambiguous
 *   (refused); an identical one is only noted.
 */
object HostInstalldTable {
    const val STUB = "Landroid/os/IInstalld\$Stub;"
    const val PROXY = "Landroid/os/IInstalld\$Stub\$Proxy;"
    private const val PREFIX = "TRANSACTION_"
    private val DEX_ENTRY = Regex("""^classes(\d*)\.dex$""")

    /**
     * One captured input, in class-loader order: a dex extracted from [jarPath]
     * ([entry] = `classes.dex`), or the whole jar ([entry] null).
     */
    data class Input(val jarPath: String, val entry: String?, val file: File, val capturePath: String)

    /** What one dex holds; null from [read] when the class is not in it. */
    data class DexTable(val methods: List<InstalldMethod>, val problems: List<String>)

    fun read(dexBytes: ByteArray): DexTable? {
        val dex = DexFile(dexBytes)
        val stubIndex = dex.classDefIndex(STUB) ?: return null
        val proxyIndex = dex.classDefIndex(PROXY)
        val problems = mutableListOf<String>()

        val codes = linkedMapOf<String, Int>()
        for (f in dex.staticFields(stubIndex)) {
            if (!f.name.startsWith(PREFIX) || f.type != "I") continue
            val v = f.intValue
            if (v == null) {
                problems += "${f.name} has no constant value"
                continue
            }
            codes[f.name.removePrefix(PREFIX)] = v
        }
        if (codes.isEmpty()) problems += "IInstalld\$Stub has no TRANSACTION_ fields"

        val sigs = mutableMapOf<String, MutableList<String>>()
        if (proxyIndex == null) {
            problems += "IInstalld\$Stub\$Proxy not found next to IInstalld\$Stub"
        } else {
            for (m in dex.methods(proxyIndex)) {
                sigs.getOrPut(m.name) { mutableListOf() } += m.signature
            }
        }
        val methods = mutableListOf<InstalldMethod>()
        for ((name, code) in codes) {
            val s = sigs[name] ?: continue
            if (s.size != 1) {
                problems += "$name appears ${s.size} times in the proxy"
                continue
            }
            methods += InstalldMethod(name, code, s.single())
        }
        return DexTable(methods.sortedBy { it.code }, problems)
    }

    /**
     * Derives the table from [inputs] (class-loader order). [jarSha256] maps
     * jar paths to the SHA-256 the probe read on the phone.
     */
    fun derive(inputs: List<Input>, jarSha256: Map<String, String>): InstalldDerivation {
        val used = inputs.map { it.capturePath }
        if (inputs.isEmpty()) return InstalldDerivation.failed("no dex file with IInstalld\$Stub was captured", used)
        data class Hit(val jar: String, val entry: String, val table: DexTable)
        val hits = mutableListOf<Hit>()
        val notes = mutableListOf<String>()
        try {
            for (input in inputs) {
                for ((entry, bytes) in dexes(input)) {
                    val t = read(bytes) ?: continue
                    hits += Hit(input.jarPath, entry, t)
                }
            }
        } catch (e: Exception) {
            return InstalldDerivation.failed("could not read the dex files: ${e.javaClass.simpleName}: ${e.message}", used)
        } catch (e: OutOfMemoryError) {
            return InstalldDerivation.failed("not enough memory to read the dex files", used)
        }
        val first = hits.firstOrNull()
            ?: return InstalldDerivation.failed("IInstalld\$Stub is in none of the captured dex files", used)
        for (other in hits.drop(1)) {
            if (other.table.methods != first.table.methods) {
                return InstalldDerivation.failed(
                    "ambiguous: ${other.jar}!${other.entry} defines a different IInstalld than ${first.jar}!${first.entry}",
                    used,
                )
            }
            notes += "${other.jar}!${other.entry} defines the same IInstalld again"
        }
        if (first.table.problems.isNotEmpty()) {
            return InstalldDerivation.failed(first.table.problems.joinToString("; "), used)
        }
        if (first.table.methods.isEmpty()) return InstalldDerivation.failed("IInstalld has no methods", used)
        return InstalldDerivation(
            methods = first.table.methods,
            sourceJar = first.jar,
            sourceEntry = first.entry,
            sourceSha256 = jarSha256[first.jar],
            inputs = used,
            error = null,
            notes = notes,
        )
    }

    /**
     * Inputs from the `installd.dex` probe's files (source `jar!entry` or a
     * whole `jar`), ordered like [classPath] (boot class path, then system
     * server class path); jars not on it go last, in capture order.
     */
    fun inputsFrom(captureDir: File, files: List<com.fahadali.oneos.core.model.CapturedFile>, classPath: List<String>): List<Input> {
        val inputs = files.map { f ->
            val bang = f.source.indexOf('!')
            if (bang >= 0) {
                Input(f.source.substring(0, bang), f.source.substring(bang + 1), File(captureDir, f.path), f.path)
            } else {
                Input(f.source, null, File(captureDir, f.path), f.path)
            }
        }
        return inputs.withIndex()
            .sortedWith(compareBy({ classPath.indexOf(it.value.jarPath).let { i -> if (i < 0) Int.MAX_VALUE else i } }, { it.index }))
            .map { it.value }
    }

    /** The dex files of one input: the file itself, or the `classes*.dex` entries of a whole jar in order. */
    private fun dexes(input: Input): Sequence<Pair<String, ByteArray>> = sequence {
        if (input.entry != null) {
            yield(input.entry to input.file.readBytes())
            return@sequence
        }
        ZipFile(input.file).use { zip ->
            val entries = zip.entries().toList()
                .filter { DEX_ENTRY.matches(it.name) }
                .sortedBy { DEX_ENTRY.matchEntire(it.name)!!.groupValues[1].ifEmpty { "1" }.toInt() }
            for (e in entries) yield(e.name to zip.getInputStream(e).use { it.readBytes() })
        }
    }
}

/**
 * The least dex reader that can answer [HostInstalldTable.read]: the header's
 * id/class-def tables, `class_data_item` (static fields and direct+virtual
 * methods) and the `encoded_array_item` of static values. Strings are read
 * on demand (descriptors are ASCII; MUTF-8 bytes decode as UTF-8). Checksums,
 * signatures and everything else (code, debug info, annotations) are never
 * touched. Anything out of bounds or malformed throws
 * [IllegalArgumentException]; the caller refuses the table rather than
 * deriving a partial one.
 */
private class DexFile(private val bytes: ByteArray) {
    data class Field(val name: String, val type: String, val intValue: Int?)
    data class Method(val name: String, val signature: String)

    private class Cursor(val bytes: ByteArray, var pos: Int) {
        fun u8(): Int {
            require(pos < bytes.size) { "dex truncated" }
            return bytes[pos++].toInt() and 0xff
        }

        fun uleb128(): Int {
            var result = 0
            var shift = 0
            while (true) {
                val b = u8()
                result = result or ((b and 0x7f) shl shift)
                if (b and 0x80 == 0) return result
                shift += 7
                require(shift < 32) { "dex uleb128 overflow" }
            }
        }

        fun skip(n: Int) {
            require(n >= 0 && pos + n <= bytes.size) { "dex truncated" }
            pos += n
        }
    }

    // Each pair is (size at the even offset, ids offset at +4) in the header.
    private val stringsSize = headerInt(OFF_STRING_IDS)
    private val stringsOff = headerInt(OFF_STRING_IDS + 4)
    private val typesSize = headerInt(OFF_TYPE_IDS)
    private val typesOff = headerInt(OFF_TYPE_IDS + 4)
    private val protosSize = headerInt(OFF_PROTO_IDS)
    private val protosOff = headerInt(OFF_PROTO_IDS + 4)
    private val fieldsSize = headerInt(OFF_FIELD_IDS)
    private val fieldsOff = headerInt(OFF_FIELD_IDS + 4)
    private val methodsSize = headerInt(OFF_METHOD_IDS)
    private val methodsOff = headerInt(OFF_METHOD_IDS + 4)
    private val classDefsSize = headerInt(OFF_CLASS_DEFS)
    private val classDefsOff = headerInt(OFF_CLASS_DEFS + 4)

    private val stringCache = mutableMapOf<Int, String>()
    private val typeCache = mutableMapOf<Int, String>()

    init {
        require(bytes.size >= HEADER_SIZE) { "dex too small (${bytes.size} bytes)" }
        require(bytes[0] == 'd'.code.toByte() && bytes[1] == 'e'.code.toByte() && bytes[2] == 'x'.code.toByte() && bytes[3] == '\n'.code.toByte()) {
            "not a dex file"
        }
        val version = String(bytes, 4, 3, Charsets.US_ASCII).toIntOrNull() ?: throw IllegalArgumentException("bad dex version")
        require(version in 35..41) { "unsupported dex version $version" }
        require(bytes[7] == 0.toByte()) { "bad dex magic" }
        // Dex 040/041 grew the header (120 bytes on Android 17's services.jar);
        // the id-table offsets below are unchanged, so accept any >= 112.
        require(headerInt(36) >= HEADER_SIZE) { "bad dex header size" }
    }

    private fun headerInt(at: Int): Int {
        if (at < 0 || at + 4 > bytes.size) return 0
        return u32(at)
    }

    private fun u16(at: Int): Int {
        require(at >= 0 && at + 2 <= bytes.size) { "dex truncated at $at" }
        return (bytes[at].toInt() and 0xff) or ((bytes[at + 1].toInt() and 0xff) shl 8)
    }

    private fun u32(at: Int): Int {
        require(at >= 0 && at + 4 <= bytes.size) { "dex truncated at $at" }
        return (bytes[at].toInt() and 0xff) or
            ((bytes[at + 1].toInt() and 0xff) shl 8) or
            ((bytes[at + 2].toInt() and 0xff) shl 16) or
            ((bytes[at + 3].toInt() and 0xff) shl 24)
    }

    private fun string(index: Int): String {
        stringCache[index]?.let { return it }
        require(index in 0 until stringsSize) { "string index $index out of range" }
        val dataAt = u32(stringsOff + index * 4)
        require(dataAt in 0 until bytes.size) { "string data offset $dataAt out of range" }
        val c = Cursor(bytes, dataAt)
        c.uleb128() // UTF-16 length; the MUTF-8 bytes are ASCII descriptors here.
        val start = c.pos
        var end = start
        while (end < bytes.size && bytes[end] != 0.toByte()) end++
        require(end < bytes.size) { "unterminated string at $dataAt" }
        return String(bytes, start, end - start, Charsets.UTF_8).also { stringCache[index] = it }
    }

    private fun type(index: Int): String {
        typeCache[index]?.let { return it }
        require(index in 0 until typesSize) { "type index $index out of range" }
        return string(u32(typesOff + index * 4)).also { typeCache[index] = it }
    }

    /** `(params)return` descriptors of proto [index]. */
    private fun signature(protoIndex: Int): String {
        require(protoIndex in 0 until protosSize) { "proto index $protoIndex out of range" }
        val at = protosOff + protoIndex * 12
        u32(at) // shorty index: unused, the descriptors say everything.
        val ret = type(u32(at + 4))
        val paramsOff = u32(at + 8)
        val params = if (paramsOff == 0) {
            ""
        } else {
            val count = u32(paramsOff)
            require(paramsOff + 4 + count * 2 <= bytes.size) { "parameter list truncated" }
            buildString {
                for (i in 0 until count) append(type(u16(paramsOff + 4 + i * 2)))
            }
        }
        return "($params)$ret"
    }

    private fun classDefAt(defIndex: Int): Int = classDefsOff + defIndex * 32

    fun classDefIndex(descriptor: String): Int? {
        for (i in 0 until classDefsSize) {
            if (type(u32(classDefAt(i))) == descriptor) return i
        }
        return null
    }

    /** One class_data_item section, indexes resolved in order (each entry is a diff). */
    private class ClassData(val fieldIndexes: List<Int>, val methodIndexes: List<Int>)

    private fun classData(defIndex: Int): ClassData {
        val dataOff = u32(classDefAt(defIndex) + 24)
        if (dataOff == 0) return ClassData(emptyList(), emptyList())
        val c = Cursor(bytes, dataOff)
        val staticFields = c.uleb128()
        val instanceFields = c.uleb128()
        val directMethods = c.uleb128()
        val virtualMethods = c.uleb128()

        fun fields(count: Int): List<Int> {
            val out = ArrayList<Int>(count)
            var idx = 0
            repeat(count) {
                idx += c.uleb128()
                c.uleb128() // access flags
                out += idx
            }
            return out
        }

        fun methods(count: Int): List<Int> {
            val out = ArrayList<Int>(count)
            var idx = 0
            repeat(count) {
                idx += c.uleb128()
                c.uleb128() // access flags
                c.uleb128() // code offset
                out += idx
            }
            return out
        }

        val staticIdx = fields(staticFields)
        fields(instanceFields)
        val methodIdx = methods(directMethods) + methods(virtualMethods)
        return ClassData(staticIdx, methodIdx)
    }

    /** Static fields of a class with their constant values (null when the field has no int constant). */
    fun staticFields(defIndex: Int): List<Field> {
        val data = classData(defIndex)
        val valuesOff = u32(classDefAt(defIndex) + 28)
        val values = if (valuesOff == 0) emptyList() else encodedArray(valuesOff)
        return data.fieldIndexes.mapIndexed { i, fieldIndex ->
            require(fieldIndex in 0 until fieldsSize) { "field index $fieldIndex out of range" }
            val at = fieldsOff + fieldIndex * 8
            val typeIdx = u16(at + 2)
            val nameIdx = u32(at + 4)
            Field(string(nameIdx), type(typeIdx), (values.getOrNull(i) as? Encoded.Int)?.value)
        }
    }

    /** Direct and virtual methods of a class, as name + `(params)return`. */
    fun methods(defIndex: Int): List<Method> {
        val data = classData(defIndex)
        return data.methodIndexes.map { methodIndex ->
            require(methodIndex in 0 until methodsSize) { "method index $methodIndex out of range" }
            val at = methodsOff + methodIndex * 8
            val protoIdx = u16(at + 2)
            val nameIdx = u32(at + 4)
            Method(string(nameIdx), signature(protoIdx))
        }
    }

    private sealed interface Encoded {
        data class Int(val value: kotlin.Int) : Encoded
        data object Other : Encoded
    }

    private fun encodedArray(at: Int): List<Encoded> {
        val c = Cursor(bytes, at)
        val count = c.uleb128()
        require(count in 0..1_000_000) { "static values count $count" }
        return List(count) { encodedValue(c) }
    }

    /**
     * One encoded_value. Only int constants are kept; every other type is
     * stepped over by its encoded size (array/annotation recurse).
     * Value types (dexlib2 ValueType): byte 0, short 2, char 3, int 4,
     * long 6, float 16, double 17, method-type 21, method-handle 22,
     * string 23, type 24, field 25, method 26, enum 27, array 28,
     * annotation 29, null 30, boolean 31 (null/boolean carry no bytes).
     */
    private fun encodedValue(c: Cursor): Encoded {
        val first = c.u8()
        val type = first and 0x1f
        val size = (first shr 5) + 1
        return when (type) {
            TYPE_ARRAY -> {
                val count = c.uleb128()
                require(count in 0..1_000_000) { "encoded array count $count" }
                repeat(count) { encodedValue(c) }
                Encoded.Other
            }
            TYPE_ANNOTATION -> {
                c.uleb128() // element type index
                val count = c.uleb128()
                require(count in 0..1_000_000) { "encoded annotation count $count" }
                repeat(count) {
                    c.uleb128() // element name index
                    encodedValue(c)
                }
                Encoded.Other
            }
            TYPE_NULL, TYPE_BOOLEAN -> Encoded.Other
            TYPE_INT -> {
                var v = 0L
                for (i in 0 until size) v = v or (c.u8().toLong() shl (8 * i))
                val shift = 64 - 8 * size
                Encoded.Int(((v shl shift) shr shift).toInt())
            }
            else -> {
                c.skip(size)
                Encoded.Other
            }
        }
    }

    private companion object {
        const val HEADER_SIZE = 112
        const val OFF_STRING_IDS = 56
        const val OFF_TYPE_IDS = 64
        const val OFF_PROTO_IDS = 72
        const val OFF_FIELD_IDS = 80
        const val OFF_METHOD_IDS = 88
        const val OFF_CLASS_DEFS = 96
        const val TYPE_INT = 4
        const val TYPE_ARRAY = 28
        const val TYPE_ANNOTATION = 29
        const val TYPE_NULL = 30
        const val TYPE_BOOLEAN = 31
    }
}
