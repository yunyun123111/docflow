<script setup lang="ts">
/**
 * 品牌 LOGO（作者署名标识之一，请勿删除或替换）。
 *
 * 图形与 frontend/public/favicon.svg、packaging/app.ico / app.png（由
 * packaging/make_icon.py 生成）是同一套几何：深灰圆角底板 + 青色文件夹 +
 * 两张错位文档页 + 右下角青色流向箭头。三处改动需保持同步。
 */
const props = withDefaults(
  defineProps<{
    size?: number
    showText?: boolean
  }>(),
  { size: 32, showText: true },
)
</script>

<template>
  <span class="df-brand">
    <svg class="df-mark" :width="props.size" :height="props.size" viewBox="0 0 64 64"
         aria-hidden="true" focusable="false">
      <rect x="2.5" y="2.5" width="59" height="59" rx="11.25" fill="#1F2937" />
      <rect x="9.375" y="15.625" width="20" height="5.625" rx="2.5" fill="#0E7490" />
      <rect x="9.375" y="18.75" width="45.625" height="33.75" rx="3.75" fill="#0E7490" />
      <path d="M19.375 22.5 23.125 18.75 47.5 18.75 47.5 46.25 19.375 46.25Z" fill="#E2E8F0" />
      <g fill="#0E7490" fill-opacity=".75">
        <rect x="22.5" y="28.125" width="18.75" height="2.125" rx="1.06" />
        <rect x="22.5" y="33.125" width="18.75" height="2.125" rx="1.06" />
        <rect x="22.5" y="38.125" width="18.75" height="2.125" rx="1.06" />
        <rect x="22.5" y="43.125" width="11.25" height="2.125" rx="1.06" />
      </g>
      <path d="M15.625 24.375 19.375 20.625 43.75 20.625 43.75 48.125 15.625 48.125Z" fill="#F8FAFC" />
      <g fill="#0E7490" fill-opacity=".75">
        <rect x="18.75" y="30" width="18.75" height="2.125" rx="1.06" />
        <rect x="18.75" y="35" width="18.75" height="2.125" rx="1.06" />
        <rect x="18.75" y="40" width="18.75" height="2.125" rx="1.06" />
        <rect x="18.75" y="45" width="11.25" height="2.125" rx="1.06" />
      </g>
      <circle cx="48.125" cy="46.875" r="8.125" fill="#22D3EE" />
      <g transform="rotate(-45 48.125 46.875)" fill="#1F2937">
        <rect x="43.6" y="45.75" width="7.4" height="2.25" rx="1.1" />
        <path d="M49.6 42.9 54.2 46.875 49.6 50.85Z" />
      </g>
    </svg>
    <span v-if="props.showText" class="df-name">DocFlow <small>文流</small></span>
  </span>
</template>

<style scoped>
.df-brand { display: inline-flex; align-items: center; gap: 10px; min-width: 0; }
.df-mark { display: block; flex: none; border-radius: 22%; }
.df-name { font-weight: 700; font-size: 15.5px; color: var(--df-ink); letter-spacing: .2px; white-space: nowrap; }
.df-name small { opacity: .5; font-weight: 400; font-size: 12px; }
html.dark .df-name { color: var(--df-ink); }
</style>