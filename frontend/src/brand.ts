/**
 * 前端侧的静态署名（唯一真源）。
 *
 * 刻意写死而不走 /api/system/brand：密码模式下接口要先登录，后端不可达时
 * 署名也必须照常显示。代价是这份常量容易被文本替换，所以「关于与授权」页
 * 会拿它与后端封印里解码出的作者名对撞一次：不一致就说明这份包被动过。
 * 真正的防改名闸门在 backend/services/brand_guard.py（XOR + Base32 + HMAC 封印）。
 */
export const BRAND_AUTHOR = 'yunyun123111'
export const BRAND_YEAR = '2026'
export const OFFICIAL_REPO = 'https://github.com/yunyun123111/docflow'
export const OFFICIAL_RELEASES = `${OFFICIAL_REPO}/releases/latest`
export const BRAND_FOOT = `© ${BRAND_YEAR} ${BRAND_AUTHOR} · 非商业使用`
/** 登录框下沿的一句话：买家在付钱之前先看到「本来就是免费的」。 */
export const LOGIN_FREE_LINE = '本软件由作者独立开发，官方渠道免费提供'
