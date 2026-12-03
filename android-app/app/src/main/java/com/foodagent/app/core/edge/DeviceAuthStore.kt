package com.foodagent.app.core.edge

import android.content.Context
import android.content.SharedPreferences
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import java.security.KeyFactory
import java.security.KeyPair
import java.security.KeyPairGenerator
import java.security.KeyStore
import java.security.PrivateKey
import java.security.Signature
import java.security.spec.ECGenParameterSpec
import java.security.spec.PKCS8EncodedKeySpec
import java.security.spec.X509EncodedKeySpec
import java.util.UUID

data class DeviceCredentials(
    val deviceId: String,
    val deviceToken: String
)

interface DeviceKeyProvider {
    fun getOrCreatePublicKeyPem(): String
    fun sign(message: String): String
}

internal object EdgeSecurePrefs {
    private const val PREF_NAME = "food_agent_edge_auth_enc_v1"

    fun open(context: Context): SharedPreferences {
        return runCatching {
            val masterKey = MasterKey.Builder(context)
                .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
                .build()
            EncryptedSharedPreferences.create(
                context,
                PREF_NAME,
                masterKey,
                EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
                EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM
            )
        }.getOrElse {
            // Fallback only on restricted emulator images lacking KeyStore AES support
            context.getSharedPreferences(PREF_NAME, Context.MODE_PRIVATE)
        }
    }
}

/**
 * Pure JVM EC P-256 key provider used as fallback when AndroidKeyStore is unavailable
 * (and directly usable in JVM unit tests). Uses identical X.509 SPKI PEM + SHA256withECDSA DER wire format.
 */
class SoftwareEcP256KeyProvider(
    private val loadStored: () -> Pair<String, String>?,
    private val saveStored: (privB64: String, pubB64: String) -> Unit
) : DeviceKeyProvider {

    private var cachedPair: KeyPair? = null

    private fun ensureKeyPair(): KeyPair {
        cachedPair?.let { return it }
        val stored = loadStored()
        val pair = if (stored != null) {
            val kf = KeyFactory.getInstance("EC")
            val priv = kf.generatePrivate(PKCS8EncodedKeySpec(java.util.Base64.getDecoder().decode(stored.first)))
            val pub = kf.generatePublic(X509EncodedKeySpec(java.util.Base64.getDecoder().decode(stored.second)))
            KeyPair(pub, priv)
        } else {
            val kpg = KeyPairGenerator.getInstance("EC")
            kpg.initialize(ECGenParameterSpec("secp256r1"))
            val generated = kpg.generateKeyPair()
            saveStored(
                java.util.Base64.getEncoder().encodeToString(generated.private.encoded),
                java.util.Base64.getEncoder().encodeToString(generated.public.encoded)
            )
            generated
        }
        cachedPair = pair
        return pair
    }

    override fun getOrCreatePublicKeyPem(): String {
        val spkiB64 = java.util.Base64.getMimeEncoder(64, byteArrayOf('\n'.code.toByte()))
            .encodeToString(ensureKeyPair().public.encoded)
        return "-----BEGIN PUBLIC KEY-----\n$spkiB64\n-----END PUBLIC KEY-----"
    }

    override fun sign(message: String): String {
        val sig = Signature.getInstance("SHA256withECDSA")
        sig.initSign(ensureKeyPair().private)
        sig.update(message.toByteArray(Charsets.UTF_8))
        return java.util.Base64.getEncoder().encodeToString(sig.sign())
    }
}

/**
 * AndroidKeyStore-backed EC P-256 key provider with PINNED provider mode (P2 #13).
 *
 * Once the installation chooses `KEYSTORE` or `SOFTWARE` on first key creation, that choice is
 * durably persisted in EncryptedSharedPreferences so registration public keys and subsequent
 * recovery signatures NEVER drift across providers!
 */
class AndroidKeystoreEcP256Provider(
    context: Context,
    private val alias: String = "food_agent_m1_device_ec_p256",
    private val prefs: SharedPreferences = EdgeSecurePrefs.open(context)
) : DeviceKeyProvider {

    private val softwareFallback = SoftwareEcP256KeyProvider(
        loadStored = {
            val priv = prefs.getString(KEY_SW_PRIV, null)
            val pub = prefs.getString(KEY_SW_PUB, null)
            if (priv != null && pub != null) priv to pub else null
        },
        saveStored = { privB64, pubB64 ->
            prefs.edit()
                .putString(KEY_SW_PRIV, privB64)
                .putString(KEY_SW_PUB, pubB64)
                .commit()
        }
    )

    private fun tryKeystorePrivateKey(allowCreate: Boolean): Pair<PrivateKey, ByteArray>? {
        return runCatching {
            val ks = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
            if (!ks.containsAlias(alias)) {
                if (!allowCreate) return null
                val kpg = KeyPairGenerator.getInstance(KeyProperties.KEY_ALGORITHM_EC, "AndroidKeyStore")
                val spec = KeyGenParameterSpec.Builder(
                    alias,
                    KeyProperties.PURPOSE_SIGN or KeyProperties.PURPOSE_VERIFY
                )
                    .setAlgorithmParameterSpec(ECGenParameterSpec("secp256r1"))
                    .setDigests(KeyProperties.DIGEST_SHA256)
                    .build()
                kpg.initialize(spec)
                kpg.generateKeyPair()
            }
            val entry = ks.getEntry(alias, null) as? KeyStore.PrivateKeyEntry ?: return null
            entry.privateKey to entry.certificate.publicKey.encoded
        }.getOrNull()
    }

    @Synchronized
    private fun resolvePinnedProviderMode(): String {
        val pinned = prefs.getString(KEY_PROVIDER_MODE, null)
        if (pinned == MODE_KEYSTORE || pinned == MODE_SOFTWARE) {
            return pinned
        }
        val chosen = if (tryKeystorePrivateKey(allowCreate = true) != null) {
            MODE_KEYSTORE
        } else {
            // Materialize software keypair immediately before pinning
            softwareFallback.getOrCreatePublicKeyPem()
            MODE_SOFTWARE
        }
        prefs.edit().putString(KEY_PROVIDER_MODE, chosen).commit()
        return chosen
    }

    override fun getOrCreatePublicKeyPem(): String {
        val mode = resolvePinnedProviderMode()
        if (mode == MODE_KEYSTORE) {
            val ksPair = tryKeystorePrivateKey(allowCreate = false)
                ?: throw IllegalStateException("Pinned AndroidKeyStore keypair missing for alias $alias")
            val spkiB64 = Base64.encodeToString(ksPair.second, Base64.NO_WRAP)
                .chunked(64)
                .joinToString("\n")
            return "-----BEGIN PUBLIC KEY-----\n$spkiB64\n-----END PUBLIC KEY-----"
        }
        return softwareFallback.getOrCreatePublicKeyPem()
    }

    override fun sign(message: String): String {
        val mode = resolvePinnedProviderMode()
        if (mode == MODE_KEYSTORE) {
            val ksPair = tryKeystorePrivateKey(allowCreate = false)
                ?: throw IllegalStateException("Pinned AndroidKeyStore keypair missing for alias $alias")
            val sig = Signature.getInstance("SHA256withECDSA")
            sig.initSign(ksPair.first)
            sig.update(message.toByteArray(Charsets.UTF_8))
            return Base64.encodeToString(sig.sign(), Base64.NO_WRAP)
        }
        return softwareFallback.sign(message)
    }

    companion object {
        private const val KEY_PROVIDER_MODE = "ec_p256_provider_mode"
        private const val MODE_KEYSTORE = "KEYSTORE"
        private const val MODE_SOFTWARE = "SOFTWARE"
        private const val KEY_SW_PRIV = "sw_priv_b64"
        private const val KEY_SW_PUB = "sw_pub_b64"
    }
}

/**
 * Manages fresh EC P-256 device registration & lost-response 409 atomic challenge recovery.
 * Stores device_token and pinned key metadata inside EncryptedSharedPreferences (P2 #13).
 * Never attempts to auto-claim unverified legacy X-Device-Id history.
 */
class DeviceAuthStore(
    context: Context,
    private val prefs: SharedPreferences = EdgeSecurePrefs.open(context),
    private val keyProvider: DeviceKeyProvider = AndroidKeystoreEcP256Provider(context, prefs = prefs)
) {
    private val mutex = Mutex()

    fun getOrCreateDeviceId(): String {
        val existing = prefs.getString(KEY_EDGE_DEVICE_ID, null)
        if (!existing.isNullOrBlank()) return existing
        val created = "and_${UUID.randomUUID().toString().replace("-", "").take(16)}"
        prefs.edit().putString(KEY_EDGE_DEVICE_ID, created).apply()
        return created
    }

    fun getCachedCredentials(baseUrl: String): DeviceCredentials? {
        val savedHost = prefs.getString(KEY_TOKEN_HOST, null)
        val token = prefs.getString(KEY_DEVICE_TOKEN, null)
        val devId = prefs.getString(KEY_EDGE_DEVICE_ID, null)
        if (devId.isNullOrBlank() || token.isNullOrBlank() || savedHost != baseUrl.trim().removeSuffix("/")) {
            return null
        }
        return DeviceCredentials(deviceId = devId, deviceToken = token)
    }

    fun clearToken() {
        prefs.edit().remove(KEY_DEVICE_TOKEN).remove(KEY_TOKEN_HOST).apply()
    }

    suspend fun ensureRegistered(
        baseUrl: String,
        appVersion: String,
        registerCall: suspend (deviceId: String, pubPem: String, nonce: String, sig: String, appVersion: String) -> RegisterApiOutcome,
        challengeCall: suspend (deviceId: String) -> String,
        recoverCall: suspend (deviceId: String, challenge: String, sig: String) -> String
    ): DeviceCredentials = mutex.withLock {
        val normalizedHost = baseUrl.trim().removeSuffix("/")
        getCachedCredentials(normalizedHost)?.let { return it }

        val deviceId = getOrCreateDeviceId()
        val pubPem = withContext(Dispatchers.Default) { keyProvider.getOrCreatePublicKeyPem() }
        val nonce = UUID.randomUUID().toString().replace("-", "")
        val regSig = withContext(Dispatchers.Default) {
            keyProvider.sign("register:$deviceId:$nonce")
        }

        val token = when (val outcome = registerCall(deviceId, pubPem, nonce, regSig, appVersion)) {
            is RegisterApiOutcome.Success -> outcome.deviceToken
            is RegisterApiOutcome.AlreadyRegistered409 -> {
                val challenge = challengeCall(deviceId)
                val recoverSig = withContext(Dispatchers.Default) {
                    keyProvider.sign("recover:$deviceId:$challenge")
                }
                recoverCall(deviceId, challenge, recoverSig)
            }
        }

        prefs.edit()
            .putString(KEY_DEVICE_TOKEN, token)
            .putString(KEY_TOKEN_HOST, normalizedHost)
            .apply()
        DeviceCredentials(deviceId = deviceId, deviceToken = token)
    }

    companion object {
        private const val KEY_EDGE_DEVICE_ID = "edge_p256_device_id"
        private const val KEY_DEVICE_TOKEN = "edge_p256_device_token"
        private const val KEY_TOKEN_HOST = "edge_p256_token_host"
    }
}

sealed interface RegisterApiOutcome {
    data class Success(val deviceToken: String) : RegisterApiOutcome
    data object AlreadyRegistered409 : RegisterApiOutcome
}
