# :app release (rewrite 10): R8 full mode + shrinkResources, mirroring
# guest/proguard-rules.pro (the same SESL stack minifies cleanly there) plus
# keeps for what only reflection, the manifest or layouts reach in this app.
# Set/version pins are no longer read reflectively (generated SetPins map),
# so no BuildConfig field-name keeps are needed for them.

# One UI Design 0.9.13+oneui8's ImmersiveScrollHelper names
# SeslImmersiveScrollBehavior, which the pinned SESL Material
# (1.14.0+1.0.47-sesl9) does not have. The helper only runs with immersive
# scroll on, which no guest layout or ToolbarLayout use turns on; R8
# otherwise refuses the release build (missing class).
# (Same rule as :guest.)
-dontwarn com.google.android.material.appbar.SeslImmersiveScrollBehavior

# BuildConfig is still generated (ROOT_SCRIPT_*, SERIES, VERSION_CODE and
# the SET_* pins other readers/tests use); keep the class itself so its
# fields survive shrinking exactly as generated.
-keep class com.fahadali.oneos.BuildConfig { *; }

# Fragments and preferences the framework instantiates by class name (from
# saved state / preference XML): SESL Fragment and Preference under the
# AndroidX names.
-keep public class * extends androidx.fragment.app.Fragment {
    public <init>();
}
-keep public class * extends androidx.preference.PreferenceFragmentCompat {
    public <init>();
}
-keep public class * extends androidx.preference.Preference {
    public <init>(android.content.Context);
    public <init>(android.content.Context, android.util.AttributeSet);
    public <init>(android.content.Context, android.util.AttributeSet, int);
}

# Custom views inflated from layouts by class name.
-keep public class * extends android.view.View {
    public <init>(android.content.Context);
    public <init>(android.content.Context, android.util.AttributeSet);
    public <init>(android.content.Context, android.util.AttributeSet, int);
}

# Parcelable creators and enum valueOf/values: standard keeps, spelled out
# for the classes reached reflectively (enum names from preferences and
# saved state, e.g. SuState.valueOf in DeviceReportActivity).
-keepclassmembers enum * {
    public static **[] values();
    public static ** valueOf(java.lang.String);
}
-keep class * implements android.os.Parcelable {
    public static final android.os.Parcelable$Creator *;
}
-keepclassmembers class * implements java.io.Serializable {
    static final long serialVersionUID;
    private static final java.io.ObjectStreamField[] serialPersistentFields;
    private void writeObject(java.io.ObjectOutputStream);
    private void readObject(java.io.ObjectInputStream);
    java.lang.Object writeReplace();
    java.lang.Object readResolve();
}

# ReportSender reads android.os.SystemProperties.get reflectively (hidden
# API on a platform class): name the member so the reach is explicit.
-keep class android.os.SystemProperties {
    public static java.lang.String get(java.lang.String);
}

# oneui-design's QrCodeScanEngine references ML Kit barcode, an optional
# dependency this app does not ship (found by the first R8 release build).
-dontwarn com.google.mlkit.**
