package com.unipeacher.palabrahub

import android.annotation.SuppressLint
import android.content.Context
import android.content.Intent
import android.content.res.Configuration
import android.graphics.Color
import android.net.Uri
import android.os.Bundle
import android.text.InputType
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.HttpAuthHandler
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import androidx.activity.OnBackPressedCallback
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat

class MainActivity : AppCompatActivity() {

    private lateinit var webView: WebView
    private val prefs by lazy { getSharedPreferences("palabrahub_prefs", Context.MODE_PRIVATE) }
    private var authPromptShowing = false
    private var authFailCount = 0

    private fun serverUrl(): String =
        (prefs.getString("server_url", null)?.takeIf { it.isNotBlank() } ?: BuildConfig.DEFAULT_URL)
            .trimEnd('/')

    private fun savedUser(): String =
        prefs.getString("auth_user", null) ?: BuildConfig.DEFAULT_USER

    private fun savedPass(): String =
        prefs.getString("auth_pass", null) ?: ""

    private fun baseHost(): String =
        try { Uri.parse(serverUrl()).host?.lowercase().orEmpty() } catch (_: Exception) { "" }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)

        applySystemBarTheme()

        val root = FrameLayout(this)
        webView = WebView(this).apply {
            layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            )
            isHapticFeedbackEnabled = true
            // Let web app handle 380ms word long-press cleanly without Android selection menu
            setOnLongClickListener { true }
            isLongClickable = false
            setBackgroundColor(if (isNightMode()) Color.parseColor("#13110F") else Color.parseColor("#FAF7F2"))
        }

        // Apply safe-area padding once at the native container and consume insets
        // so WebView does not apply env(safe-area-inset-*) a second time.
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime())
            v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
        root.addView(webView)
        setContentView(root)

        configureWebView()
        setupBackNavigation()

        if (savedInstanceState != null) {
            webView.restoreState(savedInstanceState)
        } else {
            webView.loadUrl(serverUrl())
        }
    }

    private fun isNightMode(): Boolean =
        (resources.configuration.uiMode and Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES

    private fun applySystemBarTheme() {
        val night = isNightMode()
        val bg = if (night) Color.parseColor("#13110F") else Color.parseColor("#FAF7F2")
        window.statusBarColor = bg
        window.navigationBarColor = bg
        WindowCompat.getInsetsController(window, window.decorView).apply {
            isAppearanceLightStatusBars = !night
            isAppearanceLightNavigationBars = !night
            systemBarsBehavior = WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun configureWebView() {
        CookieManager.getInstance().setAcceptCookie(true)
        CookieManager.getInstance().setAcceptThirdPartyCookies(webView, false)

        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            cacheMode = WebSettings.LOAD_DEFAULT
            mediaPlaybackRequiresUserGesture = false
            useWideViewPort = true
            loadWithOverviewMode = true
            setSupportZoom(false)
            builtInZoomControls = false
            displayZoomControls = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            userAgentString = "$userAgentString PalabraHubAndroid/1.0"
        }

        webView.webChromeClient = WebChromeClient()
        webView.webViewClient = object : WebViewClient() {

            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val uri = request?.url ?: return false
                val host = uri.host?.lowercase().orEmpty()
                val mine = baseHost()
                if (host.isEmpty() || host == mine) {
                    return false
                }
                // External links (e.g. BBC Mundo original article) open in system browser
                return try {
                    startActivity(Intent(Intent.ACTION_VIEW, uri))
                    true
                } catch (_: Exception) {
                    false
                }
            }

            override fun onReceivedHttpAuthRequest(
                view: WebView?,
                handler: HttpAuthHandler?,
                host: String?,
                realm: String?
            ) {
                if (handler == null) return
                val u = savedUser()
                val p = savedPass()
                if (u.isNotBlank() && p.isNotBlank() && authFailCount < 1) {
                    authFailCount++
                    handler.proceed(u, p)
                    return
                }
                if (authPromptShowing) {
                    handler.cancel()
                    return
                }
                authPromptShowing = true
                runOnUiThread {
                    showLoginDialog(handler)
                }
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                super.onPageFinished(view, url)
                authFailCount = 0
            }

            override fun onReceivedError(
                view: WebView?,
                request: WebResourceRequest?,
                error: WebResourceError?
            ) {
                if (request?.isForMainFrame == true) {
                    val desc = error?.description?.toString() ?: "网络连接失败"
                    val html = """
                        <html><body style="font-family:sans-serif;background:#FAF7F2;color:#1A1714;padding:40px 24px;text-align:center;">
                        <h2 style="margin-bottom:8px;">无法连接 PalabraHub</h2>
                        <p style="color:#6E655B;font-size:14px;">$desc</p>
                        <p style="color:#6E655B;font-size:12px;">${serverUrl()}</p>
                        <button onclick="location.href='${serverUrl()}'" style="margin-top:20px;padding:12px 28px;border:none;border-radius:12px;background:#B84323;color:#fff;font-size:15px;font-weight:bold;">重试</button>
                        </body></html>
                    """.trimIndent()
                    view?.loadDataWithBaseURL(null, html, "text/html", "UTF-8", null)
                }
            }
        }
    }

    private fun showLoginDialog(handler: HttpAuthHandler) {
        val pad = (18 * resources.displayMetrics.density).toInt()
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad / 2, pad, 0)
        }
        val hintView = TextView(this).apply {
            text = "首次登录会自动保存账号密码，后续免输直进。"
            textSize = 12f
            setTextColor(Color.parseColor("#6E655B"))
            setPadding(0, 0, 0, pad / 2)
        }
        val urlInput = EditText(this).apply {
            setHint("服务器地址")
            setText(serverUrl())
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
        }
        val userInput = EditText(this).apply {
            setHint("用户名")
            setText(savedUser())
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PERSON_NAME
        }
        val passInput = EditText(this).apply {
            setHint("密码")
            setText(savedPass())
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        }
        container.addView(hintView)
        container.addView(urlInput)
        container.addView(userInput)
        container.addView(passInput)

        AlertDialog.Builder(this)
            .setTitle("登录 PalabraHub")
            .setView(container)
            .setCancelable(false)
            .setPositiveButton("登录并记住") { _, _ ->
                authPromptShowing = false
                val oldUrl = serverUrl()
                val newUrl = urlInput.text.toString().trim().trimEnd('/').ifBlank { BuildConfig.DEFAULT_URL }
                val u = userInput.text.toString().trim()
                val p = passInput.text.toString()
                prefs.edit()
                    .putString("server_url", newUrl)
                    .putString("auth_user", u)
                    .putString("auth_pass", p)
                    .apply()
                authFailCount = 0
                if (newUrl != oldUrl) {
                    handler.cancel()
                    webView.loadUrl(newUrl)
                } else {
                    handler.proceed(u, p)
                }
            }
            .setNegativeButton("取消") { _, _ ->
                authPromptShowing = false
                handler.cancel()
            }
            .show()
    }

    private fun setupBackNavigation() {
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                webView.evaluateJavascript(
                    "(function(){ return Boolean(window.__PH_API__ && window.__PH_API__.handleBack && window.__PH_API__.handleBack()); })()"
                ) { result ->
                    if (result == "true") return@evaluateJavascript
                    if (webView.canGoBack()) {
                        webView.goBack()
                    } else {
                        isEnabled = false
                        onBackPressedDispatcher.onBackPressed()
                    }
                }
            }
        })
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        webView.saveState(outState)
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        applySystemBarTheme()
    }
}
