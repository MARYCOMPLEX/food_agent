import React, { useState, useEffect, useRef, useCallback } from 'react'
import { Modal, QRCode, Steps, Button, Alert, Space, Typography, Spin, Input } from 'antd'
import {
  ReloadOutlined,
  CloseCircleOutlined,
  SafetyCertificateOutlined,
  CopyOutlined,
  LinkOutlined,
  GlobalOutlined,
  KeyOutlined,
  WarningOutlined,
} from '@ant-design/icons'
import { platformLoginApi } from '../../features/platform-login/api/platformLoginApi'
import { platformAccountsApi } from '../../features/platform-accounts/api/platformAccountsApi'
import { API_BASE_URL } from '../../shared/api/config'
import { useToast } from '../../context/ToastContext'
import { FoodAgentIcon } from '../brand/FoodAgentIcon'

export type PlatformType = 'xhs_pc' | 'dianping' | 'xiecheng' | string

interface QrLoginModalProps {
  isOpen: boolean
  platform: PlatformType
  accountRef?: string
  onClose: () => void
  onSuccess?: () => void
}

type LoginStep = 'creating' | 'ready' | 'scanned' | 'success' | 'expired' | 'failed'

const CHALLENGE_URL_RE = /https?:\/\/(?:verify\.meituan\.com|(?:www\.|m\.)?dianping\.com)[^\s"'<>]+/i

function pickChallengeUrl(...candidates: Array<unknown>): string | null {
  for (const item of candidates) {
    if (typeof item !== 'string' || !item.trim()) continue
    const trimmed = item.trim()
    if (trimmed.startsWith('http://') || trimmed.startsWith('https://')) {
      return trimmed
    }
    const matched = trimmed.match(CHALLENGE_URL_RE)
    if (matched && matched[0]) {
      return matched[0].replace(/[).,;\]]+$/, '')
    }
  }
  return null
}

export function QrLoginModal({ isOpen, platform, accountRef = 'default', onClose, onSuccess }: QrLoginModalProps) {
  const { showToast } = useToast()
  const [step, setStep] = useState<LoginStep>('creating')
  const [qrValue, setQrValue] = useState<string>('')
  const [qrImageUrl, setQrImageUrl] = useState<string | null>(null)
  const [remainingSeconds, setRemainingSeconds] = useState<number>(180)
  const [errorMessage, setErrorMessage] = useState<string | null>(null)
  const [challengeUrl, setChallengeUrl] = useState<string | null>(null)
  const [imageLoaded, setImageLoaded] = useState<boolean>(false)
  const [imageRetryCount, setImageRetryCount] = useState<number>(0)
  const [hasQrLoaded, setHasQrLoaded] = useState<boolean>(false)
  const [browserMode, setBrowserMode] = useState<boolean>(false)
  const [clientTabMode, setClientTabMode] = useState<boolean>(false)
  const [helperCommand, setHelperCommand] = useState<string>('')
  const [launchingBrowser, setLaunchingBrowser] = useState<boolean>(false)
  const [showCookiePanel, setShowCookiePanel] = useState<boolean>(false)
  const [cookieInput, setCookieInput] = useState<string>('')
  const [importingCookie, setImportingCookie] = useState<boolean>(false)

  const pollIntervalRef = useRef<NodeJS.Timeout | null>(null)
  const countdownIntervalRef = useRef<NodeJS.Timeout | null>(null)
  const isMountedRef = useRef<boolean>(true)

  const platformName =
    platform === 'xhs_pc' ? '小红书 (PC端)' :
    (platform === 'xiecheng' || platform === 'ctrip') ? '携程' :
    platform === 'dianping' ? '大众点评' : platform
  const appName =
    platform === 'xhs_pc' ? '小红书 App' :
    (platform === 'xiecheng' || platform === 'ctrip') ? '携程旅行 App' :
    platform === 'dianping' ? '大众点评 App' : `${platform} App`

  const [retryNonce, setRetryNonce] = useState<number>(0)
  const activeFlowIdRef = useRef<string | null>(null)
  const flowCompletedRef = useRef<boolean>(false)

  const cancelActiveFlow = useCallback((reason: string) => {
    const fid = activeFlowIdRef.current
    if (fid && !flowCompletedRef.current) {
      activeFlowIdRef.current = null
      flowCompletedRef.current = true
      platformLoginApi.cancelLogin(fid, reason).catch(() => {})
    }
  }, [])

  const startLoginFlow = useCallback(() => {
    cancelActiveFlow('user_refresh')
    setBrowserMode(false)
    setRetryNonce((n) => n + 1)
  }, [cancelActiveFlow])

  const markAccountSuccessAndClose = useCallback(
    (toastText?: string) => {
      flowCompletedRef.current = true
      setStep('success')
      setChallengeUrl(null)
      setErrorMessage(null)
      platformAccountsApi.saveAccountLocally({
        platform,
        account_ref: accountRef,
        alias: `${platformName} 授权号`,
        status: 'active',
        health: 'healthy',
        last_login_at: new Date().toISOString(),
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      })
      showToastRef.current(toastText || `${platformName} 扫码授权成功！已恢复在线可用`, 'success')
      setTimeout(() => {
        if (isMountedRef.current) {
          onSuccessRef.current?.()
          onCloseRef.current()
        }
      }, 1000)
    },
    [platform, accountRef, platformName],
  )

  const handleModalClose = useCallback(() => {
    cancelActiveFlow('user_cancelled')
    onClose()
  }, [cancelActiveFlow, onClose])

  const onSuccessRef = useRef(onSuccess)
  onSuccessRef.current = onSuccess
  const onCloseRef = useRef(onClose)
  onCloseRef.current = onClose
  const showToastRef = useRef(showToast)
  showToastRef.current = showToast

  const stopTimers = useCallback(() => {
    if (pollIntervalRef.current) {
      clearInterval(pollIntervalRef.current)
      pollIntervalRef.current = null
    }
    if (countdownIntervalRef.current) {
      clearInterval(countdownIntervalRef.current)
      countdownIntervalRef.current = null
    }
  }, [])

  const handleCopyChallengeUrl = useCallback(async () => {
    if (!challengeUrl) return
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(challengeUrl)
      } else {
        const el = document.createElement('textarea')
        el.value = challengeUrl
        document.body.appendChild(el)
        el.select()
        document.execCommand('copy')
        document.body.removeChild(el)
      }
      showToast('已复制风控验证链接', 'success')
    } catch {
      showToast('复制失败，请直接选中上方链接复制', 'error')
    }
  }, [challengeUrl, showToast])

  const handleStartBrowserLogin = useCallback(async () => {
    setLaunchingBrowser(true)
    setErrorMessage(null)
    stopTimers()
    cancelActiveFlow('switch_to_browser')
    flowCompletedRef.current = false
    try {
      const flow = await platformLoginApi.startBrowserAssistedLogin(platform, accountRef)
      const flowId = (flow as any)?.flow_id
      if (!flowId) {
        throw new Error('未能启动本机浏览器辅助登录会话')
      }
      const launchMode = String((flow as any)?.launch_mode || 'server_gui')
      const loginUrl = String((flow as any)?.login_url || 'https://www.xiaohongshu.com/explore')
      if (launchMode === 'client_tab') {
        setClientTabMode(true)
        setHelperCommand(String((flow as any)?.helper_command || '.\\.venv\\Scripts\\python.exe scripts\\xhs_browser_login.py'))
        setShowCookiePanel(true)
        window.open(loginUrl, '_blank', 'noopener,noreferrer')
      } else {
        setClientTabMode(false)
      }
      activeFlowIdRef.current = flowId
      setBrowserMode(true)
      setHasQrLoaded(true)
      setRemainingSeconds(180)
      setStep('ready')

      const countdownId = setInterval(() => {
        setRemainingSeconds((prev) => {
          if (prev <= 1) {
            clearInterval(countdownId)
            flowCompletedRef.current = true
            setStep('expired')
            return 0
          }
          return prev - 1
        })
      }, 1000)
      countdownIntervalRef.current = countdownId

      const pollId = setInterval(async () => {
        try {
          const pollRes = await platformLoginApi.pollLoginStatus(flowId)
          const rawState =
            (pollRes as any)?.state ||
            (pollRes as any)?.status ||
            (pollRes as any)?.data?.state ||
            (pollRes as any)?.flow?.state ||
            ''
          const flowState = String(rawState).toLowerCase()
          if (['success', 'succeeded', 'authenticated', 'logged_in', 'active'].includes(flowState)) {
            stopTimers()
            markAccountSuccessAndClose(`${platformName} 浏览器辅助登录成功！会话已同步`)
          } else if (flowState === 'expired') {
            stopTimers()
            flowCompletedRef.current = true
            setStep('expired')
          } else if (flowState === 'failed' || flowState === 'cancelled' || flowState === 'canceled') {
            stopTimers()
            flowCompletedRef.current = true
            setStep('failed')
            setErrorMessage(
              (pollRes as any)?.error_message ||
                (pollRes as any)?.data?.error_message ||
                '浏览器窗口已关闭或未完成登录，请重试',
            )
          }
        } catch {
          // Ignore transient poll error
        }
      }, 2000)
      pollIntervalRef.current = pollId
    } catch (err: any) {
      setStep('failed')
      setErrorMessage(err?.response?.data?.message || err?.message || '拉起本机浏览器失败，请改用手动导入 Cookie')
    } finally {
      setLaunchingBrowser(false)
    }
  }, [platform, accountRef, platformName, stopTimers, cancelActiveFlow, markAccountSuccessAndClose])

  const handleImportCookie = useCallback(async () => {
    const trimmed = cookieInput.trim()
    if (!trimmed) {
      showToast('请先粘贴小红书 Cookie 内容', 'error')
      return
    }
    setImportingCookie(true)
    setErrorMessage(null)
    try {
      await platformLoginApi.importCookieSession(platform, accountRef, trimmed)
      stopTimers()
      cancelActiveFlow('cookie_imported')
      setCookieInput('')
      setShowCookiePanel(false)
      markAccountSuccessAndClose(`${platformName} Cookie 会话验证并导入成功！`)
    } catch (err: any) {
      const msg = err?.response?.data?.message || err?.message || '导入的 Cookie 校验未通过，请确认包含有效 web_session'
      setErrorMessage(msg)
      showToast(msg, 'error')
    } finally {
      setImportingCookie(false)
    }
  }, [cookieInput, platform, accountRef, platformName, stopTimers, cancelActiveFlow, markAccountSuccessAndClose, showToast])

  useEffect(() => {
    isMountedRef.current = isOpen
    if (!isOpen) {
      stopTimers()
      return
    }

    let isCancelled = false
    activeFlowIdRef.current = null
    flowCompletedRef.current = false
    stopTimers()
    setStep('creating')
    setErrorMessage(null)
    setChallengeUrl(null)
    setRemainingSeconds(180)
    setImageLoaded(false)
    setImageRetryCount(0)
    setHasQrLoaded(false)
    setBrowserMode(false)

    platformAccountsApi
      .getAccount(platform, accountRef)
      .then((acc) => {
        if (isCancelled) return
        const url = pickChallengeUrl((acc as any)?.challenge_url)
        if (url) setChallengeUrl(url)
      })
      .catch(() => {})

    const resolveApiAssetUrl = (rawUrl: string) =>
      rawUrl.startsWith('/') && API_BASE_URL ? `${API_BASE_URL}${rawUrl}` : rawUrl

    const runFlow = async () => {
      try {
        setErrorMessage(null)
        setQrImageUrl(null)
        setQrValue('')
        setImageLoaded(false)
        setImageRetryCount(0)

        const flow = await platformLoginApi.startQrLogin(platform, accountRef, {
          forceNew: retryNonce > 0,
        })
        const initialChallengeUrl = pickChallengeUrl(
          (flow as any)?.challenge_url,
          (flow as any)?.flow?.challenge_url,
          (flow as any)?.error_message,
          (flow as any)?.flow?.error_message,
        )
        if (!isCancelled && initialChallengeUrl) {
          setChallengeUrl(initialChallengeUrl)
        }
        const flowId = (flow as any)?.flow_id || (flow as any)?.flow?.flow_id
        if (isCancelled || !flowId) return
        activeFlowIdRef.current = flowId

        let presentation: any = null
        for (let attempt = 0; attempt < 10; attempt++) {
          if (isCancelled) return
          try {
            presentation = await platformLoginApi.getQrPresentation(flowId)
            if (presentation) break
          } catch (err: any) {
            if (attempt < 9) {
              await new Promise((r) => setTimeout(r, 1000))
            } else {
              throw err
            }
          }
        }
        if (isCancelled || !presentation) return

        setRemainingSeconds(presentation.expires_in_seconds || 180)

        if (presentation.image_url) {
          setQrImageUrl(resolveApiAssetUrl(presentation.image_url))
          setQrValue('')
        } else if (presentation.presentation_ref?.startsWith('/')) {
          setQrImageUrl(resolveApiAssetUrl(presentation.presentation_ref))
          setQrValue('')
        } else {
          const code = presentation.qr_code_data || presentation.qr_code_url || presentation.presentation_ref || ''
          setQrValue(code)
          setQrImageUrl(null)
        }
        setHasQrLoaded(true)
        setStep('ready')

        const countdownId = setInterval(() => {
          if (isCancelled) {
            clearInterval(countdownId)
            return
          }
          setRemainingSeconds((prev) => {
            if (prev <= 1) {
              clearInterval(countdownId)
              flowCompletedRef.current = true
              setStep('expired')
              return 0
            }
            return prev - 1
          })
        }, 1000)
        countdownIntervalRef.current = countdownId

        const pollIntervalMs = platform === 'xhs_pc' ? 3500 : 2000
        const pollId = setInterval(async () => {
          if (isCancelled) {
            clearInterval(pollId)
            return
          }
          try {
            const pollRes = await platformLoginApi.pollLoginStatus(flowId)
            if (isCancelled) {
              clearInterval(pollId)
              return
            }
            const rawState = (pollRes as any)?.state || (pollRes as any)?.status || (pollRes as any)?.data?.state || (pollRes as any)?.flow?.state || ''
            const flowState = String(rawState).toLowerCase()
            const isSuccess = ['success', 'succeeded', 'authenticated', 'logged_in', 'active'].includes(flowState) ||
                              Boolean((pollRes as any)?.logged_in) ||
                              Boolean((pollRes as any)?.data?.logged_in)

            if (isSuccess) {
              clearInterval(pollId)
              pollIntervalRef.current = null
              markAccountSuccessAndClose()
            } else if (flowState === 'polling' || flowState === 'scanned' || flowState === 'waiting_for_confirmation') {
              setStep('scanned')
            } else if (flowState === 'expired') {
              flowCompletedRef.current = true
              clearInterval(pollId)
              pollIntervalRef.current = null
              setStep('expired')
            } else if (flowState === 'failed' || flowState === 'cancelled' || flowState === 'canceled') {
              flowCompletedRef.current = true
              clearInterval(pollId)
              pollIntervalRef.current = null
              setStep('failed')
              const failMsg = (pollRes as any)?.error_message || (pollRes as any)?.data?.error_message || (pollRes as any)?.flow?.error_message || '登录失败，请重试'
              setErrorMessage(failMsg)
              const polledChallengeUrl = pickChallengeUrl(
                (pollRes as any)?.challenge_url,
                (pollRes as any)?.data?.challenge_url,
                (pollRes as any)?.flow?.challenge_url,
                failMsg,
              )
              if (polledChallengeUrl) {
                setChallengeUrl(polledChallengeUrl)
              }
            }
          } catch {
            // Temporary network error during poll, continue polling
          }
        }, pollIntervalMs)
        pollIntervalRef.current = pollId
      } catch (err: any) {
        if (!isCancelled) {
          flowCompletedRef.current = true
          stopTimers()
          setStep('failed')
          const msg = err?.response?.data?.message || err?.message || '生成登录二维码失败，请检查网络通道'
          setErrorMessage(msg)
          const errChallengeUrl = pickChallengeUrl(
            err?.response?.data?.challenge_url,
            err?.response?.data?.data?.challenge_url,
            msg,
          )
          if (errChallengeUrl) {
            setChallengeUrl(errChallengeUrl)
          }
        }
      }
    }

    runFlow()

    return () => {
      isCancelled = true
      stopTimers()
    }
  }, [isOpen, platform, accountRef, platformName, retryNonce, stopTimers, markAccountSuccessAndClose])

  const isSecondaryVerification = Boolean(
    errorMessage && /(?:461|471|二次验证|二次安全验证|风控|verifytype)/i.test(errorMessage),
  )

  let currentStepIndex = 0
  if (step === 'scanned' || (step === 'failed' && hasQrLoaded)) currentStepIndex = 1
  if (step === 'success') currentStepIndex = 2

  let qrStatus: 'loading' | 'expired' | 'scanned' | 'active' = 'active'
  if (step === 'creating') qrStatus = 'loading'
  if (step === 'expired') qrStatus = 'expired'
  if (step === 'scanned') qrStatus = 'scanned'

  return (
    <Modal
      open={isOpen}
      onCancel={handleModalClose}
      title={
        <Space align="center" size={8}>
          <FoodAgentIcon size="sm" variant="tinted" />
          <span>{platformName} 账号扫码登录</span>
        </Space>
      }
      footer={null}
      destroyOnHidden
      centered
      width={460}
    >
      <Space orientation="vertical" size="middle" style={{ width: '100%', marginTop: 8 }}>
        <Steps
          size="small"
          current={currentStepIndex}
          status={step === 'failed' ? 'error' : 'process'}
          items={[
            { title: '手机扫码' },
            { title: '确认授权' },
            { title: '登录成功' },
          ]}
        />

        <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'center', padding: '16px 0' }}>
          {step === 'failed' ? (
            <div
              style={{
                width: 200,
                height: 200,
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                justifyContent: 'center',
                background: isSecondaryVerification ? '#fffbe6' : '#fafafa',
                borderRadius: 8,
                border: isSecondaryVerification ? '1px dashed #ffe58f' : '1px dashed #ffccc7',
                padding: 16,
                textAlign: 'center',
                gap: 10,
              }}
            >
              {isSecondaryVerification ? (
                <WarningOutlined style={{ fontSize: 32, color: '#faad14' }} />
              ) : (
                <CloseCircleOutlined style={{ fontSize: 32, color: '#ff4d4f' }} />
              )}
              <Typography.Text type="secondary" style={{ fontSize: 13, fontWeight: 500 }}>
                {isSecondaryVerification
                  ? '触发平台二次安全验证'
                  : hasQrLoaded
                  ? '扫码确认未完成'
                  : '二维码获取失败'}
              </Typography.Text>
              <Button size="small" icon={<ReloadOutlined />} onClick={startLoginFlow}>
                重新获取二维码
              </Button>
            </div>
          ) : browserMode ? (
            <div
              style={{
                width: clientTabMode ? 270 : 220,
                minHeight: 190,
                display: 'flex',
                flexDirection: 'column',
                alignItems: 'center',
                justifyContent: 'center',
                background: '#f6ffed',
                borderRadius: 8,
                border: '1px solid #b7eb8f',
                padding: 16,
                textAlign: 'center',
                gap: 10,
              }}
            >
              <Spin />
              <Typography.Text strong style={{ fontSize: 13, color: '#389e0d' }}>
                {clientTabMode ? '已在当前浏览器新标签页打开小红书' : '已拉起本机浏览器窗口'}
              </Typography.Text>
              <Typography.Text type="secondary" style={{ fontSize: 12, lineHeight: 1.5 }}>
                {clientTabMode
                  ? '当前后端运行在隔离后台会话中。请在新标签页登录后于下方粘贴 Cookie，或在本地终端执行一键扫码脚本（完成后此处自动生效）：'
                  : '请在弹出的浏览器中完成小红书扫码登录（如遇旋转验证码请一并完成），成功后将自动同步会话。'}
              </Typography.Text>
              {clientTabMode && helperCommand && (
                <Button
                  size="small"
                  icon={<CopyOutlined />}
                  onClick={() => {
                    navigator.clipboard?.writeText(helperCommand)
                    showToast('已复制本地终端一键扫码命令', 'success')
                  }}
                >
                  复制终端一键扫码命令
                </Button>
              )}
            </div>
          ) : qrImageUrl ? (
            <div
              style={{
                position: 'relative',
                width: 200,
                height: 200,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                background: '#fff',
                borderRadius: 8,
                border: '1px solid #f0f0f0',
                overflow: 'hidden',
              }}
            >
              {(!imageLoaded || qrStatus === 'loading') && (
                <div style={{ position: 'absolute', inset: 0, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', background: '#fff', zIndex: 1, padding: 16, textAlign: 'center' }}>
                  {imageRetryCount >= 30 ? (
                    <>
                      <Typography.Text type="secondary" style={{ marginBottom: 8, fontSize: 12 }}>
                        二维码加载超时
                      </Typography.Text>
                      <Button size="small" icon={<ReloadOutlined />} onClick={startLoginFlow}>
                        点击重试
                      </Button>
                    </>
                  ) : (
                    <Space orientation="vertical" align="center" size={12}>
                      <Spin />
                      <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                        正在生成二维码，约需3~5秒...
                      </Typography.Text>
                    </Space>
                  )}
                </div>
              )}
              <img
                key={`${qrImageUrl}-${imageRetryCount}`}
                src={
                  imageRetryCount > 0
                    ? `${qrImageUrl}${qrImageUrl.includes('?') ? '&' : '?'}t=${imageRetryCount}`
                    : qrImageUrl
                }
                alt="登录二维码"
                onLoad={() => setImageLoaded(true)}
                onError={() => {
                  setImageLoaded(false)
                  if (imageRetryCount < 30) {
                    setTimeout(() => setImageRetryCount((c) => c + 1), 1000)
                  }
                }}
                style={{
                  width: '100%',
                  height: '100%',
                  objectFit: 'contain',
                  display: imageLoaded ? 'block' : 'none',
                }}
              />
              {qrStatus === 'expired' && (
                <div
                  style={{
                    position: 'absolute',
                    inset: 0,
                    zIndex: 2,
                    background: 'rgba(255,255,255,0.85)',
                    display: 'flex',
                    flexDirection: 'column',
                    alignItems: 'center',
                    justifyContent: 'center',
                  }}
                >
                  <Typography.Text type="secondary" style={{ marginBottom: 8 }}>
                    二维码已失效
                  </Typography.Text>
                  <Button size="small" icon={<ReloadOutlined />} onClick={startLoginFlow}>
                    点击刷新
                  </Button>
                </div>
              )}
              {qrStatus === 'scanned' && (
                <div
                  style={{
                    position: 'absolute',
                    inset: 0,
                    zIndex: 2,
                    background: 'rgba(255,255,255,0.85)',
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'center',
                  }}
                >
                  <Typography.Text strong style={{ color: '#52c41a' }}>
                    已扫码，请在手机上确认
                  </Typography.Text>
                </div>
              )}
            </div>
          ) : (
            <QRCode
              value={qrValue || 'https://passport.ctrip.com'}
              status={qrStatus}
              onRefresh={startLoginFlow}
              size={200}
            />
          )}

          <Typography.Text type="secondary" style={{ marginTop: 12, fontSize: 13, textAlign: 'center' }}>
            {step === 'creating'
              ? '正在连接服务并获取登录二维码...'
              : browserMode && step !== 'failed' && step !== 'expired' && step !== 'success'
              ? `正在等待本机浏览器内完成登录验证，剩余 ${remainingSeconds} 秒`
              : step === 'failed'
              ? isSecondaryVerification
                ? '纯协议扫码被小红书要求二次验证，请使用下方浏览器验证或导入 Cookie'
                : hasQrLoaded
                ? '扫码确认后换取会话未通过，请重试或使用下方备用方式'
                : '获取二维码失败，请检查服务状态后重试'
              : step === 'expired'
              ? '二维码已过期，请点击重新获取'
              : step === 'scanned'
              ? '已在移动端扫描，请在手机上确认授权登录'
              : step === 'success'
              ? '授权成功，正在写入本地凭据状态...'
              : `请使用手机 ${appName} 扫码，有效时间 ${remainingSeconds} 秒`}
          </Typography.Text>
        </div>

        {platform === 'xhs_pc' && step !== 'success' && (
          <Alert
            type={isSecondaryVerification ? 'warning' : 'info'}
            showIcon
            icon={<GlobalOutlined />}
            title={
              isSecondaryVerification
                ? '二次验证兜底通道（支持网页验证码）'
                : '备用授权方式（如遇 HTTP 471 风控验证可使用）'
            }
            description={
              <Space orientation="vertical" size={8} style={{ width: '100%', marginTop: 6 }}>
                <Space size={8} wrap>
                  <Button
                    size="small"
                    type={isSecondaryVerification ? 'primary' : 'default'}
                    icon={<GlobalOutlined />}
                    loading={launchingBrowser}
                    disabled={launchingBrowser}
                    onClick={handleStartBrowserLogin}
                  >
                    {browserMode && step === 'ready' ? '重新弹出本机浏览器窗口' : '打开本机浏览器扫码验证'}
                  </Button>
                  <Button
                    size="small"
                    icon={<KeyOutlined />}
                    onClick={() => setShowCookiePanel((v) => !v)}
                  >
                    {showCookiePanel ? '收起 Cookie 导入' : '手动导入 Cookie'}
                  </Button>
                </Space>
                {showCookiePanel && (
                  <Space orientation="vertical" size={6} style={{ width: '100%', marginTop: 4 }}>
                    <Input.TextArea
                      rows={3}
                      value={cookieInput}
                      onChange={(e) => setCookieInput(e.target.value)}
                      placeholder="粘贴已登录小红书网页版的完整 Cookie（或包含 web_session=... 的内容）"
                      style={{ fontSize: 12, fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace' }}
                    />
                    <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
                      <Button
                        size="small"
                        type="primary"
                        loading={importingCookie}
                        onClick={handleImportCookie}
                      >
                        验证并导入会话
                      </Button>
                    </div>
                  </Space>
                )}
              </Space>
            }
          />
        )}

        {challengeUrl && (
          <Alert
            title="检测到风控验证页面（Challenge URL）"
            description={
              <Space orientation="vertical" size={8} style={{ width: '100%', marginTop: 4 }}>
                <div
                  style={{
                    fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
                    fontSize: 12,
                    lineHeight: 1.5,
                    padding: '6px 8px',
                    background: 'rgba(0, 0, 0, 0.04)',
                    borderRadius: 6,
                    wordBreak: 'break-all',
                    userSelect: 'all',
                  }}
                >
                  {challengeUrl}
                </div>
                <Space size={8} wrap>
                  <Button size="small" type="primary" ghost icon={<CopyOutlined />} onClick={handleCopyChallengeUrl}>
                    复制验证链接
                  </Button>
                  <Button
                    size="small"
                    icon={<LinkOutlined />}
                    onClick={() => window.open(challengeUrl, '_blank', 'noopener,noreferrer')}
                  >
                    新标签页打开
                  </Button>
                </Space>
              </Space>
            }
            type="warning"
            showIcon
          />
        )}

        {errorMessage && (
          <Alert title="错误提示" description={errorMessage} type="error" showIcon />
        )}

        <Alert
          title="合规保障与只读授权"
          description="系统仅调取公开评论检索能力，Cookie凭据仅保存在当前运行实例并严格脱敏。"
          type="info"
          showIcon
          icon={<SafetyCertificateOutlined />}
        />

        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 8 }}>
          <Button onClick={handleModalClose}>取消</Button>
          {(step === 'expired' || step === 'failed') && (
            <Button type="primary" icon={<ReloadOutlined />} onClick={startLoginFlow}>
              重新获取二维码
            </Button>
          )}
        </div>
      </Space>
    </Modal>
  )
}
