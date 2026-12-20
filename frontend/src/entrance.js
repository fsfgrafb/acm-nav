// React 重建节点前保存服务端首屏动画；布局阶段接续同一条时间线，避免二次入场。
const selector = '.service-section, .nav-card';
const names = new Set(['section-in', 'card-in']);
export function captureEntrance(root) {
  const capturedAt = performance.now();
  const startedAt = window.navEntranceStartedAt ?? capturedAt;
  const saved = Array.from(root.querySelectorAll(selector), element => {
    const style = getComputedStyle(element);
    const animation = element.getAnimations?.().find(entry => names.has(entry.animationName));
    return {
      animation, startTime: animation?.startTime, delay: parseFloat(style.animationDelay) * 1000 || 0,
      duration: parseFloat(style.animationDuration) * 1000 || 0,
      elapsed: animation ? animation.currentTime : capturedAt - startedAt,
      native: typeof element.getAnimations === 'function',
    };
  });
  return nextRoot => {
    nextRoot.querySelectorAll(selector).forEach((element, index) => {
      const previous = saved[index];
      if (!previous) return;
      const animation = element.getAnimations?.().find(entry => names.has(entry.animationName));
      if (animation && previous.animation) {
        if (previous.startTime != null) animation.startTime = previous.startTime;
        else animation.currentTime = (previous.elapsed || 0) + performance.now() - capturedAt;
      } else if (animation && previous.native) {
        animation.finish(); // 服务端动画已完成，不再播放。
      } else {
        const elapsed = previous.elapsed + performance.now() - capturedAt;
        element.style.animationDelay = `${previous.delay - elapsed}ms`;
      }
    });
  };
}
