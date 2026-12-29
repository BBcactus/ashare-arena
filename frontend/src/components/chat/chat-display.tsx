import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from "react";
import { SlidersHorizontal } from "lucide-react";

import { Button } from "@/components/ui/button";
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from "@/components/ui/popover";
import { SegmentedControl } from "@/components/ui/segmented-control";
import { Switch } from "@/components/ui/switch";
import {
  CHAT_DISPLAY_STORAGE_KEY,
  DEFAULT_CHAT_DISPLAY,
  parseChatDisplayPrefs,
  serializeChatDisplayPrefs,
  type ChatDisplayPrefs,
  type QueueMode,
} from "@/lib/chat-display";

interface ChatDisplayContextValue extends ChatDisplayPrefs {
  setShowTools: (value: boolean) => void;
  setShowThinking: (value: boolean) => void;
  setShowTokens: (value: boolean) => void;
  setHideProcessOnEnd: (value: boolean) => void;
  setQueueMode: (value: QueueMode) => void;
}

/**
 * 没有 Provider 时一律显示：详情页等复用 `MessageBubble` 的地方不该被对话页的偏好牵连。
 */
const FALLBACK: ChatDisplayContextValue = {
  ...DEFAULT_CHAT_DISPLAY,
  setShowTools: () => {},
  setShowThinking: () => {},
  setShowTokens: () => {},
  setHideProcessOnEnd: () => {},
  setQueueMode: () => {},
};

const ChatDisplayContext = createContext<ChatDisplayContextValue | null>(null);

/**
 * 对话页显示偏好（工具调用 / 思考过程 / Token 用量 / 完成后隐藏过程 / 排队模式），localStorage 持久化。
 *
 * 用 Context 而不是全局 store：偏好只属于当前对话页，跨页面的 `MessageBubble`
 * 走 fallback 全显示即可。首帧用默认值渲染、挂载后再读 localStorage——
 * 服务端渲染 / 首屏不会因为读不到存储而闪空白。
 * Provider 在 ChatPage 顶部，DM 与群聊共用同一份偏好；切换会话/reload 后仍生效。
 */
export function ChatDisplayProvider({ children }: { children: ReactNode }) {
  const [prefs, setPrefs] = useState<ChatDisplayPrefs>(DEFAULT_CHAT_DISPLAY);

  useEffect(() => {
    try {
      setPrefs(
        parseChatDisplayPrefs(window.localStorage.getItem(CHAT_DISPLAY_STORAGE_KEY))
      );
    } catch {
      /* 隐私模式下读不到：保持默认 */
    }
  }, []);

  const update = useCallback((patch: Partial<ChatDisplayPrefs>) => {
    setPrefs((prev) => {
      const next = { ...prev, ...patch };
      try {
        window.localStorage.setItem(
          CHAT_DISPLAY_STORAGE_KEY,
          serializeChatDisplayPrefs(next)
        );
      } catch {
        /* 写不进去只影响下次打开，不打断这次 */
      }
      return next;
    });
  }, []);

  const value = useMemo<ChatDisplayContextValue>(
    () => ({
      ...prefs,
      setShowTools: (showTools) => update({ showTools }),
      setShowThinking: (showThinking) => update({ showThinking }),
      setShowTokens: (showTokens) => update({ showTokens }),
      setHideProcessOnEnd: (hideProcessOnEnd) =>
        update({ hideProcessOnEnd }),
      setQueueMode: (queueMode) => update({ queueMode }),
    }),
    [prefs, update]
  );

  return (
    <ChatDisplayContext.Provider value={value}>
      {children}
    </ChatDisplayContext.Provider>
  );
}

/** 读显示偏好：没有 Provider 时返回全显示的 fallback。 */
export function useChatDisplay(): ChatDisplayContextValue {
  return useContext(ChatDisplayContext) ?? FALLBACK;
}

/**
 * 右上角的显示开关：工具调用 / 思考过程 / Token 用量 / 完成后隐藏过程 / 排队模式，
 * DM 与群聊共用。
 * `mergeSupported=false`（群聊）时仍显示模式项，但明确标注群聊只逐条投递、不合并。
 */
export function ChatDisplayToggle({
  mergeSupported = true,
}: {
  mergeSupported?: boolean;
}) {
  const {
    showTools,
    showThinking,
    showTokens,
    hideProcessOnEnd,
    queueMode,
    setShowTools,
    setShowThinking,
    setShowTokens,
    setHideProcessOnEnd,
    setQueueMode,
  } = useChatDisplay();
  const options = [
    { value: "one-by-one" as const, label: "逐条发送" },
    { value: "merged" as const, label: "合并发送", disabled: !mergeSupported },
  ];
  const shownQueueMode: QueueMode = mergeSupported ? queueMode : "one-by-one";

  return (
    <Popover>
      <PopoverTrigger asChild>
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-7"
          aria-label="显示设置"
        >
          <SlidersHorizontal className="size-4" />
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-60 space-y-3 p-3">
        <div className="flex items-center justify-between gap-3">
          <span className="text-xs">工具调用</span>
          <Switch
            checked={showTools}
            onCheckedChange={setShowTools}
            aria-label="显示工具调用"
          />
        </div>
        <div className="flex items-center justify-between gap-3">
          <span className="text-xs">思考过程</span>
          <Switch
            checked={showThinking}
            onCheckedChange={setShowThinking}
            aria-label="显示思考过程"
          />
        </div>
        <div className="flex items-center justify-between gap-3">
          <span className="text-xs">Token 用量</span>
          <Switch
            checked={showTokens}
            onCheckedChange={setShowTokens}
            aria-label="显示 Token 用量"
          />
        </div>
        <div className="flex items-center justify-between gap-3">
          <span className="text-xs">完成后隐藏过程</span>
          <Switch
            checked={hideProcessOnEnd}
            onCheckedChange={setHideProcessOnEnd}
            aria-label="完成后隐藏过程"
          />
        </div>
        <div className="space-y-1.5 border-t pt-2.5">
          <span className="text-xs">排队模式</span>
          <SegmentedControl<QueueMode>
            options={options}
            value={shownQueueMode}
            onValueChange={mergeSupported ? setQueueMode : undefined}
            className="w-full"
          />
          <p className="text-[11px] text-muted-foreground">
            {!mergeSupported
              ? "群聊仅逐条投递，不合并消息"
              : shownQueueMode === "merged"
                ? "待发消息合入下一轮"
                : "每条独立一轮，默认"}
          </p>
        </div>
      </PopoverContent>
    </Popover>
  );
}
