package com.fahadali.oneos.core.safety

import com.fahadali.oneos.core.model.CapturedFile
import com.fahadali.oneos.core.model.InstalldMethod
import com.fahadali.oneos.core.model.InstalldTableFormat
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.util.zip.ZipEntry
import java.util.zip.ZipFile
import java.util.zip.ZipOutputStream

class HostInstalldTableTest {
    @get:Rule
    val tmp = TemporaryFolder()

    private val fixture = File(System.getProperty("oneos.installdFixture") ?: "../../../switcher/patches/host_installd.txt")

    private val sample = listOf(
        InstalldMethod("createUserData", 1, "(Ljava/lang/String;III)V"),
        InstalldMethod("destroyUserData", 2, "(Ljava/lang/String;II)V"),
        InstalldMethod("createAppData", 4, "(Landroid/os/CreateAppDataArgs;)Landroid/os/CreateAppDataResult;"),
        InstalldMethod("getAppSize", 13, "(Ljava/lang/String;[Ljava/lang/String;IIII[J[Ljava/lang/String;)[J"),
    )

    // --- Minimal dex writer (no dexlib2 in the tests either, rewrite 10) ----
    // Builds exactly the sections the parser reads: header, string/type/
    // proto/field/method ids, class defs, string data, type lists,
    // class_data and the static-values encoded array. Checksums stay zero;
    // the parser does not read them.
    private data class DexField(val name: String, val type: String, val intValue: Int? = null, val stringValue: String? = null)
    private data class DexClass(
        val descriptor: String,
        val superclass: String?,
        val staticFields: List<DexField> = emptyList(),
        val virtualMethods: List<Pair<String, String>> = emptyList(), // name to "(params)return"
    )

    private fun buildDex(classes: List<DexClass>): ByteArray {
        val strings = mutableListOf<String>()
        val stringIdx = mutableMapOf<String, Int>()
        fun string(s: String): Int = stringIdx.getOrPut(s) { strings += s; strings.lastIndex }
        val types = mutableListOf<String>()
        val typeIdx = mutableMapOf<String, Int>()
        fun type(desc: String): Int {
            string(desc)
            return typeIdx.getOrPut(desc) { types += desc; types.lastIndex }
        }
        val protos = mutableListOf<Pair<String, List<String>>>() // return, params
        val protoIdx = mutableMapOf<Pair<String, List<String>>, Int>()
        fun proto(params: List<String>, ret: String): Int {
            type(ret)
            params.forEach { type(it) }
            return protoIdx.getOrPut(ret to params) { protos += (ret to params); protos.lastIndex }
        }
        data class FieldId(val cls: String, val name: String, val type: String)
        val fields = mutableListOf<FieldId>()
        val fieldIdx = mutableMapOf<FieldId, Int>()
        fun field(cls: String, name: String, ty: String): Int {
            type(cls); type(ty); string(name)
            val f = FieldId(cls, name, ty)
            return fieldIdx.getOrPut(f) { fields += f; fields.lastIndex }
        }
        data class MethodId(val cls: String, val name: String, val proto: Int)
        val methods = mutableListOf<MethodId>()
        val methodIdx = mutableMapOf<MethodId, Int>()
        fun method(cls: String, name: String, params: List<String>, ret: String): Int {
            type(cls); string(name)
            val m = MethodId(cls, name, proto(params, ret))
            return methodIdx.getOrPut(m) { methods += m; methods.lastIndex }
        }
        fun parseSig(sig: String): Pair<List<String>, String> {
            val params = Regex("""\[*(L[^;]+;|[ZBSCIJFD])""")
                .findAll(sig.substringAfter('(').substringBefore(')')).map { it.value }.toList()
            return params to sig.substringAfter(')')
        }

        // Registration pass: class defs in the given order.
        val classType = classes.map { type(it.descriptor) }
        val superType = classes.map { it.superclass?.let { s -> type(s) } ?: -1 }
        val classFields = classes.map { c -> c.staticFields.map { f -> field(c.descriptor, f.name, f.type) } }
        val classMethods = classes.map { c ->
            c.virtualMethods.map { (name, sig) -> val (p, r) = parseSig(sig); method(c.descriptor, name, p, r) }
        }
        classes.forEach { c -> c.staticFields.forEach { f -> f.stringValue?.let { string(it) } } }
        string("V") // a shorty string for every proto_id

        fun ulebSize(v: Int): Int {
            var n = 1
            var x = v ushr 7
            while (x != 0) { n++; x = x ushr 7 }
            return n
        }
        fun encodedIntSize(v: Int): Int {
            var size = 1
            while (true) {
                // The truncated size-byte value must round-trip (sign-extended).
                val shift = 8 * size
                val mask = (1L shl shift) - 1
                val truncated = (v.toLong() and mask).let { if (it >= (1L shl (shift - 1))) it - (1L shl shift) else it }
                if (truncated == v.toLong() || size >= 4) break
                size++
            }
            return 1 + size
        }
        fun encodedStringSize(s: String): Int {
            val idx = stringIdx.getValue(s)
            var size = 1
            while (idx shr (8 * size) != 0 && size < 4) size++
            return 1 + size
        }
        // Data-section layout simulation (string data, type lists, class data, static values).
        val headerSize = 112
        val idsSize = strings.size * 4 + types.size * 4 + protos.size * 12 + fields.size * 8 + methods.size * 8 + classes.size * 32
        val dataStart = headerSize + idsSize
        var cursor = dataStart
        val stringOffs = strings.map { s -> val at = cursor; cursor += ulebSize(s.length) + s.toByteArray(Charsets.UTF_8).size + 1; at }
        val paramLists = protos.map { it.second }.distinct().filter { it.isNotEmpty() }
        val paramListOffs = paramLists.associateWith { params ->
            cursor += (4 - cursor % 4) % 4
            val at = cursor
            cursor += 4 + params.size * 2
            at
        }
        fun classDataSize(c: DexClass, fIdx: List<Int>, mIdx: List<Int>): Int {
            var size = 4
            var prev = 0
            for (i in fIdx) { size += ulebSize(i - prev) + ulebSize(0x9); prev = i }
            prev = 0
            for (i in mIdx) { size += ulebSize(i - prev) + ulebSize(0x401) + ulebSize(0); prev = i }
            return size
        }
        val classDataOffs = classes.mapIndexed { i, c ->
            val at = cursor
            cursor += classDataSize(c, classFields[i], classMethods[i])
            at
        }
        val staticValuesOffs = classes.map { c ->
            if (c.staticFields.isEmpty()) 0 else {
                val at = cursor
                var size = ulebSize(c.staticFields.size)
                for (f in c.staticFields) size += if (f.stringValue != null) encodedStringSize(f.stringValue) else encodedIntSize(f.intValue!!)
                cursor += size
                at
            }
        }
        val total = cursor
        val out = ByteArray(total)
        var pos = 0
        fun put16(at: Int, v: Int) { out[at] = v.toByte(); out[at + 1] = (v shr 8).toByte() }
        fun put32(at: Int, v: Int) { put16(at, v); put16(at + 2, v shr 16) }
        fun writeUleb(v0: Int) {
            var v = v0
            while (true) {
                if (v ushr 7 == 0) { out[pos++] = v.toByte(); return }
                out[pos++] = ((v and 0x7f) or 0x80).toByte()
                v = v ushr 7
            }
        }
        fun writeEncodedInt(v: Int) {
            val size = encodedIntSize(v) - 1
            out[pos++] = (4 or ((size - 1) shl 5)).toByte()
            for (i in 0 until size) out[pos++] = (v shr (8 * i)).toByte()
        }
        fun writeEncodedString(s: String) {
            val idx = stringIdx.getValue(s)
            var size = 1
            while (idx shr (8 * size) != 0 && size < 4) size++
            out[pos++] = (23 or ((size - 1) shl 5)).toByte()
            for (i in 0 until size) out[pos++] = (idx shr (8 * i)).toByte()
        }

        // Header.
        "dex\n035\u0000".toByteArray(Charsets.US_ASCII).copyInto(out, 0)
        put32(32, total); put32(36, 112); put32(40, 0x12345678)
        val stringIdsOff = headerSize
        val typeIdsOff = stringIdsOff + strings.size * 4
        val protoIdsOff = typeIdsOff + types.size * 4
        val fieldIdsOff = protoIdsOff + protos.size * 12
        val methodIdsOff = fieldIdsOff + fields.size * 8
        val classDefsOff = methodIdsOff + methods.size * 8
        put32(56, strings.size); put32(60, stringIdsOff)
        put32(64, types.size); put32(68, typeIdsOff)
        put32(72, protos.size); put32(76, protoIdsOff)
        put32(80, fields.size); put32(84, fieldIdsOff)
        put32(88, methods.size); put32(92, methodIdsOff)
        put32(96, classes.size); put32(100, classDefsOff)
        put32(104, total - dataStart); put32(108, dataStart)
        strings.forEachIndexed { i, _ -> put32(stringIdsOff + i * 4, stringOffs[i]) }
        types.forEachIndexed { i, desc -> put32(typeIdsOff + i * 4, stringIdx.getValue(desc)) }
        protos.forEachIndexed { i, (ret, params) ->
            val at = protoIdsOff + i * 12
            put32(at, stringIdx.getValue("V"))
            put32(at + 4, typeIdx.getValue(ret))
            put32(at + 8, if (params.isEmpty()) 0 else paramListOffs.getValue(params))
        }
        fields.forEachIndexed { i, f ->
            val at = fieldIdsOff + i * 8
            put16(at, typeIdx.getValue(f.cls)); put16(at + 2, typeIdx.getValue(f.type)); put32(at + 4, stringIdx.getValue(f.name))
        }
        methods.forEachIndexed { i, m ->
            val at = methodIdsOff + i * 8
            put16(at, typeIdx.getValue(m.cls)); put16(at + 2, m.proto); put32(at + 4, stringIdx.getValue(m.name))
        }
        classes.forEachIndexed { i, _ ->
            val at = classDefsOff + i * 32
            put32(at, classType[i]); put32(at + 4, 0x401); put32(at + 8, superType[i])
            put32(at + 12, 0); put32(at + 16, -1); put32(at + 20, 0)
            put32(at + 24, classDataOffs[i]); put32(at + 28, staticValuesOffs[i])
        }
        // String data.
        strings.forEachIndexed { i, s ->
            pos = stringOffs[i]
            writeUleb(s.length)
            s.toByteArray(Charsets.UTF_8).copyInto(out, pos)
            pos += s.toByteArray(Charsets.UTF_8).size
            out[pos] = 0
        }
        paramListOffs.forEach { (params, off) ->
            put32(off, params.size)
            params.forEachIndexed { i, p -> put16(off + 4 + i * 2, typeIdx.getValue(p)) }
        }
        classes.forEachIndexed { i, c ->
            pos = classDataOffs[i]
            writeUleb(classFields[i].size); writeUleb(0); writeUleb(0); writeUleb(classMethods[i].size)
            var prev = 0
            for (fi in classFields[i]) { writeUleb(fi - prev); writeUleb(0x9); prev = fi }
            prev = 0
            for (mi in classMethods[i]) { writeUleb(mi - prev); writeUleb(0x401); writeUleb(0); prev = mi }
        }
        classes.forEachIndexed { i, c ->
            if (staticValuesOffs[i] != 0) {
                pos = staticValuesOffs[i]
                writeUleb(c.staticFields.size)
                for (f in c.staticFields) if (f.stringValue != null) writeEncodedString(f.stringValue) else writeEncodedInt(f.intValue!!)
            }
        }
        return out
    }

    /** A dex with IInstalld$Stub (codes) and $Proxy (methods), like AIDL generates. */
    private fun installdDex(
        methods: List<InstalldMethod>,
        extraProxy: List<InstalldMethod> = emptyList(),
        withProxy: Boolean = true,
        otherClass: Boolean = true,
    ): ByteArray {
        val classes = mutableListOf(
            DexClass(
                HostInstalldTable.STUB, "Landroid/os/Binder;",
                // The AIDL DESCRIPTOR string comes first, like on the phone: the
                // parser must step over its string value to reach the codes.
                staticFields = listOf(DexField("DESCRIPTOR", "Ljava/lang/String;", stringValue = "android.os.IInstalld")) +
                    methods.map { DexField("TRANSACTION_${it.name}", "I", intValue = it.code) },
            ),
        )
        if (withProxy) {
            classes += DexClass(
                HostInstalldTable.PROXY, "Ljava/lang/Object;",
                virtualMethods = (methods + extraProxy).map { it.name to it.signature } + ("asBinder" to "()Landroid/os/IBinder;"),
            )
        }
        if (otherClass) {
            classes += DexClass("Lcom/android/server/pm/Installer;", "Ljava/lang/Object;")
        }
        return buildDex(classes)
    }

    private fun emptyDex(): ByteArray = buildDex(listOf(DexClass("Lcom/example/Other;", "Ljava/lang/Object;")))

    private fun file(name: String, bytes: ByteArray) = tmp.newFile(name).also { it.writeBytes(bytes) }

    private fun jar(name: String, vararg entries: Pair<String, ByteArray>): File {
        val f = tmp.newFile(name)
        ZipOutputStream(f.outputStream()).use { z ->
            for ((n, b) in entries) {
                z.putNextEntry(ZipEntry(n))
                z.write(b)
                z.closeEntry()
            }
        }
        return f
    }

    @Test
    fun readsCodesAndSignatures() {
        val t = HostInstalldTable.read(installdDex(sample))!!
        assertEquals(emptyList<String>(), t.problems)
        assertEquals(sample, t.methods)
        assertNull(HostInstalldTable.read(emptyDex()))
    }

    @Test
    fun derivesFromAnExtractedDexAndWritesAValidTable() {
        val dex = file("classes2.dex", installdDex(sample))
        val sha = "e".repeat(64)
        val d = HostInstalldTable.derive(
            listOf(HostInstalldTable.Input("/system/framework/services.jar", "classes2.dex", dex, "installd/x/classes2.dex")),
            mapOf("/system/framework/services.jar" to sha),
        )
        assertNull(d.error)
        assertEquals("/system/framework/services.jar", d.sourceJar)
        assertEquals("classes2.dex", d.sourceEntry)
        assertEquals(sha, d.sourceSha256)
        assertEquals(sample, d.methods)
        val fp = "samsung/q8qxxx/q8q:17/CP2A.260605.016/F976BXXS3AZIJ:user/release-keys"
        val table = InstalldTableFormat.write(fp, d.sourceJar!!, d.sourceSha256!!, d.methods)
        assertEquals(emptyList<String>(), InstalldTableFormat.validate(table, fp))
    }

    @Test
    fun derivesFromAWholeJarInEntryOrder() {
        val j = jar("services.jar", "classes.dex" to emptyDex(), "classes2.dex" to installdDex(sample), "res/x.txt" to byteArrayOf(1))
        val d = HostInstalldTable.derive(listOf(HostInstalldTable.Input("/system/framework/services.jar", null, j, "installd/services.jar")), emptyMap())
        assertNull(d.error)
        assertEquals("classes2.dex", d.sourceEntry)
        assertNull(d.sourceSha256)
        assertEquals(4, d.methods.size)
    }

    @Test
    fun firstInClassLoaderOrderWinsAndDifferentLaterCopiesAreAmbiguous() {
        val boot = file("boot.dex", installdDex(sample.take(2)))
        val services = file("services.dex", installdDex(sample))
        val captured = listOf(
            CapturedFile("installd/services/classes.dex", "/system/framework/services.jar!classes.dex", 1, "x", 0),
            CapturedFile("installd/boot/classes.dex", "/system/framework/framework.jar!classes.dex", 1, "x", 0),
        )
        val dir = tmp.newFolder("cap")
        File(dir, "installd/services").mkdirs()
        File(dir, "installd/boot").mkdirs()
        services.copyTo(File(dir, "installd/services/classes.dex"))
        boot.copyTo(File(dir, "installd/boot/classes.dex"))
        val inputs = HostInstalldTable.inputsFrom(dir, captured, listOf("/system/framework/framework.jar", "/system/framework/services.jar"))
        assertEquals(listOf("/system/framework/framework.jar", "/system/framework/services.jar"), inputs.map { it.jarPath })
        val d = HostInstalldTable.derive(inputs, emptyMap())
        assertTrue(d.error!!.startsWith("ambiguous"))

        // The same table twice is fine (noted).
        val same = HostInstalldTable.derive(
            listOf(
                HostInstalldTable.Input("/a.jar", "classes.dex", services, "a"),
                HostInstalldTable.Input("/b.jar", "classes.dex", file("same.dex", installdDex(sample)), "b"),
            ),
            emptyMap(),
        )
        assertNull(same.error)
        assertEquals("/a.jar", same.sourceJar)
        assertEquals(1, same.notes.size)
    }

    @Test
    fun refusesOverloadsMissingProxyAndNoClass() {
        val overloaded = installdDex(sample, extraProxy = listOf(InstalldMethod("destroyUserData", 2, "(Ljava/lang/String;I)V")))
        val overload = HostInstalldTable.derive(
            listOf(HostInstalldTable.Input("/s.jar", "classes.dex", file("o.dex", overloaded), "o")),
            emptyMap(),
        )
        assertTrue(overload.error!!.contains("destroyUserData appears 2 times"))

        val noProxy = HostInstalldTable.derive(
            listOf(HostInstalldTable.Input("/s.jar", "classes.dex", file("p.dex", installdDex(sample, withProxy = false)), "p")),
            emptyMap(),
        )
        assertTrue(noProxy.error!!.contains("Proxy not found"))

        val none = HostInstalldTable.derive(listOf(HostInstalldTable.Input("/s.jar", "classes.dex", file("n.dex", emptyDex()), "n")), emptyMap())
        assertTrue(none.error!!.contains("none of the captured"))
        assertTrue(HostInstalldTable.derive(emptyList(), emptyMap()).error!!.contains("no dex"))

        val garbage = HostInstalldTable.derive(listOf(HostInstalldTable.Input("/s.jar", "classes.dex", file("g.dex", ByteArray(100)), "g")), emptyMap())
        assertTrue(garbage.error!!.startsWith("could not read"))
    }

    /** Run with ONEOS_HOST_SERVICES_JAR=<F8U services.jar>: must equal host_installd.txt (85 methods). */
    @Test
    fun f8uServicesJarReproducesTheScriptTable() {
        val path = System.getProperty("oneos.hostServicesJar")
        assumeTrue("ONEOS_HOST_SERVICES_JAR not set", path != null && File(path).isFile)
        val expected = InstalldTableFormat.parseLegacy(fixture.readText())
        val jar = File(path!!)
        val d = HostInstalldTable.derive(listOf(HostInstalldTable.Input("/system/framework/services.jar", null, jar, "services.jar")), emptyMap())
        assertNull(d.error)
        assertEquals(85, d.methods.size)
        assertEquals(expected, d.methods)
        // Extracted the way the probe does it (unzip -p of the entry) gives the same.
        val entry = ZipFile(jar).use { z -> z.getInputStream(z.getEntry(d.sourceEntry)).readBytes() }
        val fromDex = HostInstalldTable.derive(listOf(HostInstalldTable.Input("/system/framework/services.jar", d.sourceEntry, file("services.dex", entry), "x")), emptyMap())
        assertEquals(expected, fromDex.methods)
    }
}
