import { type ReactNode } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ErrorBoundary } from '@/components/error-boundary';
import { Toaster } from '@/components/ui/toaster';
import { TooltipProvider } from '@/components/ui/tooltip';
import NotFound from '@/pages/not-found';
import { ArrowDown, ArrowUpRight, Bell, ChartNoAxesCombined, MessageCircle, ScanSearch } from 'lucide-react';
import {
  Route,
  Switch,
  useLocation,
  Router as WouterRouter,
} from 'wouter';

const queryClient = new QueryClient();

function Home() {
  return (
    <main className="page-grain min-h-[100dvh] overflow-hidden">
      <div className="mx-auto w-full max-w-[1280px] px-6 sm:px-10 lg:px-16">
        <header className="flex h-[82px] items-center justify-between border-b border-[hsl(var(--border)/.75)]">
          <a href="#top" className="flex items-center gap-3" aria-label="Gold Analysis Bot home">
            <span className="grid size-9 place-items-center rounded-full border border-[hsl(var(--accent)/.55)] text-[hsl(var(--accent))]">
              <span className="block h-[15px] w-[15px] rotate-45 border border-current" />
            </span>
            <span className="text-[13px] font-semibold tracking-[-.02em]">Gold Analysis Bot</span>
          </a>
          <a
            className="group inline-flex items-center gap-2 text-[12px] font-semibold text-[hsl(var(--foreground))] transition-colors hover:text-[hsl(var(--accent))]"
            href="https://web.telegram.org/"
            target="_blank"
            rel="noreferrer"
            data-testid="link-telegram-nav"
          >
            Open Telegram <ArrowUpRight className="size-3.5 transition-transform group-hover:-translate-y-0.5 group-hover:translate-x-0.5" />
          </a>
        </header>

        <section id="top" className="relative grid min-h-[640px] items-center gap-10 py-16 md:min-h-[690px] md:grid-cols-[1.04fr_.96fr] md:py-20">
          <div className="reveal relative z-10 max-w-[600px]">
            <div className="mono mb-7 flex items-center gap-3 text-[10px] uppercase tracking-[.2em] text-[hsl(var(--muted-foreground))]">
              <span className="h-px w-7 bg-[hsl(var(--accent))]" />
              A focused companion for gold analysis
            </div>
            <h1 className="serif max-w-[590px] text-[clamp(3.75rem,8vw,7.2rem)] leading-[.88] tracking-[-.045em] text-[hsl(var(--foreground))]">
              Read the <em className="font-normal text-[hsl(var(--accent))]">signal.</em>
            </h1>
            <p className="mt-8 max-w-[440px] text-[15px] leading-[1.8] text-[hsl(var(--muted-foreground))]">
              Gold Analysis Bot helps make gold-market context easier to follow, with analysis and alerts delivered where you already chat.
            </p>
            <div className="mt-9 flex flex-wrap items-center gap-5">
              <a
                href="https://web.telegram.org/"
                target="_blank"
                rel="noreferrer"
                className="inline-flex min-h-12 items-center gap-3 rounded-full bg-[hsl(var(--primary))] px-6 text-[13px] font-semibold text-[hsl(var(--primary-foreground))] transition-transform hover:-translate-y-0.5 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-4 focus-visible:outline-[hsl(var(--accent))]"
                data-testid="link-telegram-hero"
              >
                <MessageCircle className="size-4" />
                Find us in Telegram
                <ArrowUpRight className="size-3.5" />
              </a>
              <span className="text-[11px] text-[hsl(var(--muted-foreground))]">Analysis and alerts live in Telegram</span>
            </div>
          </div>

          <div className="reveal-late relative mx-auto w-full max-w-[550px] md:ml-auto">
            <div className="absolute -right-5 -top-8 h-40 w-40 rounded-full bg-[hsl(var(--accent)/.09)] blur-3xl" />
            <div className="relative aspect-[1.02/1] overflow-hidden rounded-[48%_48%_46%_46%] border border-[hsl(var(--accent)/.25)] bg-[linear-gradient(145deg,hsl(42_38%_92%),hsl(42_28%_88%))]">
              <div className="absolute inset-[8%] rounded-[48%] border border-[hsl(var(--accent)/.22)]" />
              <div className="absolute inset-[17%] rounded-[48%] border border-[hsl(var(--accent)/.18)]" />
              <div className="absolute left-1/2 top-1/2 h-[72%] w-px -translate-x-1/2 -translate-y-1/2 bg-[hsl(var(--accent)/.25)]" />
              <div className="absolute left-1/2 top-1/2 h-px w-[72%] -translate-x-1/2 -translate-y-1/2 bg-[hsl(var(--accent)/.25)]" />
              <svg className="absolute inset-[10%] h-[80%] w-[80%]" viewBox="0 0 400 400" fill="none" aria-label="Abstract gold analysis line illustration" role="img">
                <path d="M26 263C69 252 84 207 122 219C160 231 163 161 203 172C240 183 255 121 287 137C321 154 338 97 374 82" stroke="hsl(43 64% 43%)" strokeWidth="2" strokeLinecap="round" strokeDasharray="4 7" />
                <path d="M24 311C83 302 102 271 148 281C192 290 203 245 248 253C290 261 315 222 376 228" stroke="hsl(176 28% 28% / .45)" strokeWidth="1.5" strokeLinecap="round" />
                <path d="M26 263C69 252 84 207 122 219C160 231 163 161 203 172C240 183 255 121 287 137C321 154 338 97 374 82V354H26V263Z" fill="url(#area)" />
                <circle cx="287" cy="137" r="5" fill="hsl(42 36% 96%)" stroke="hsl(43 64% 43%)" strokeWidth="2" />
                <circle cx="374" cy="82" r="5" fill="hsl(43 64% 43%)" />
                <path d="M374 82V354" stroke="hsl(43 64% 43% / .3)" strokeDasharray="3 6" />
                <defs>
                  <linearGradient id="area" x1="200" y1="82" x2="200" y2="354" gradientUnits="userSpaceOnUse">
                    <stop stopColor="hsl(43 64% 43%)" stopOpacity=".14" />
                    <stop offset="1" stopColor="hsl(43 64% 43%)" stopOpacity="0" />
                  </linearGradient>
                </defs>
              </svg>
              <div className="absolute left-[7%] top-[47%] -rotate-90 mono text-[9px] uppercase tracking-[.22em] text-[hsl(var(--muted-foreground)/.75)]">Context over noise</div>
              <div className="absolute bottom-[14%] left-1/2 -translate-x-1/2 whitespace-nowrap rounded-full border border-[hsl(var(--accent)/.25)] bg-[hsl(var(--background)/.55)] px-4 py-2 mono text-[9px] uppercase tracking-[.19em] text-[hsl(var(--foreground)/.7)] backdrop-blur-sm">
                Analysis · delivered in chat
              </div>
            </div>
            <div className="absolute -bottom-1 right-0 flex items-center gap-2 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-4 py-2.5 shadow-[0_10px_35px_hsl(176_28%_17%/.08)]">
              <span className="size-1.5 rounded-full bg-[hsl(var(--accent))]" />
              <span className="mono text-[9px] uppercase tracking-[.14em] text-[hsl(var(--muted-foreground))]">A clearer view, in your chat</span>
            </div>
          </div>
          <a href="#how-it-works" className="absolute bottom-7 left-0 hidden items-center gap-2 mono text-[9px] uppercase tracking-[.18em] text-[hsl(var(--muted-foreground))] md:flex" data-testid="link-scroll-how">
            Scroll to explore <ArrowDown className="size-3" />
          </a>
        </section>

        <section id="how-it-works" className="border-t border-[hsl(var(--border)/.8)] py-16 md:py-20">
          <div className="grid gap-10 md:grid-cols-[.7fr_1.3fr] md:gap-20">
            <div>
              <p className="mono text-[10px] uppercase tracking-[.2em] text-[hsl(var(--accent))]">01 / The role</p>
              <h2 className="serif mt-4 max-w-[300px] text-4xl leading-[.98] tracking-[-.025em] md:text-[3.3rem]">A little more context.</h2>
            </div>
            <div className="max-w-[620px]">
              <p className="text-[15px] leading-[1.85] text-[hsl(var(--muted-foreground))]">
                The bot is a Telegram-based companion for gold-market analysis. It shares analytical context and can send alerts, so you can keep up with the conversation in one familiar place.
              </p>
              <div className="mt-8 grid gap-0 border-y border-[hsl(var(--border))] sm:grid-cols-3">
                <div className="py-5 sm:pr-5">
                  <ChartNoAxesCombined className="mb-4 size-[18px] text-[hsl(var(--accent))]" />
                  <h3 className="text-[12px] font-semibold">Market analysis</h3>
                  <p className="mt-1.5 text-[11px] leading-[1.7] text-[hsl(var(--muted-foreground))]">Structured perspective on gold.</p>
                </div>
                <div className="border-t border-[hsl(var(--border))] py-5 sm:border-l sm:border-t-0 sm:px-5">
                  <ScanSearch className="mb-4 size-[18px] text-[hsl(var(--accent))]" />
                  <h3 className="text-[12px] font-semibold">Useful context</h3>
                  <p className="mt-1.5 text-[11px] leading-[1.7] text-[hsl(var(--muted-foreground))]">Signal-focused notes, in chat.</p>
                </div>
                <div className="border-t border-[hsl(var(--border))] py-5 sm:border-l sm:border-t-0 sm:pl-5">
                  <Bell className="mb-4 size-[18px] text-[hsl(var(--accent))]" />
                  <h3 className="text-[12px] font-semibold">Telegram alerts</h3>
                  <p className="mt-1.5 text-[11px] leading-[1.7] text-[hsl(var(--muted-foreground))]">Notifications delivered to Telegram.</p>
                </div>
              </div>
            </div>
          </div>
        </section>

        <section className="relative mb-16 overflow-hidden rounded-[4px] bg-[hsl(var(--primary))] px-7 py-10 text-[hsl(var(--primary-foreground))] sm:px-12 md:mb-24 md:flex md:items-center md:justify-between md:px-16 md:py-14">
          <div className="absolute -right-10 -top-28 h-64 w-64 rounded-full border border-[hsl(var(--accent)/.3)]" />
          <div className="absolute -right-2 -top-20 h-48 w-48 rounded-full border border-[hsl(var(--accent)/.24)]" />
          <div className="relative">
            <p className="mono text-[9px] uppercase tracking-[.2em] text-[hsl(var(--accent)/.95)]">02 / Where to find it</p>
            <h2 className="serif mt-3 text-4xl leading-none tracking-[-.02em] sm:text-5xl">The conversation is in Telegram.</h2>
            <p className="mt-3 max-w-[480px] text-[12px] leading-[1.75] text-[hsl(var(--primary-foreground)/.7)]">
              Open Telegram and search for Gold Analysis Bot to find the bot. This page is an introduction; analysis and alerts are shared in Telegram.
            </p>
          </div>
          <a
            href="https://web.telegram.org/"
            target="_blank"
            rel="noreferrer"
            className="relative mt-7 inline-flex min-h-11 shrink-0 items-center gap-3 rounded-full border border-[hsl(var(--accent)/.7)] px-5 text-[12px] font-semibold transition-colors hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--primary-foreground))] md:ml-10 md:mt-0"
            data-testid="link-telegram-footer"
          >
            Open Telegram <ArrowUpRight className="size-3.5" />
          </a>
        </section>

        <footer className="flex flex-col gap-3 border-t border-[hsl(var(--border)/.8)] py-6 text-[10px] text-[hsl(var(--muted-foreground))] sm:flex-row sm:items-center sm:justify-between">
          <span className="font-semibold tracking-[-.01em] text-[hsl(var(--foreground))]">Gold Analysis Bot</span>
          <span>Informational page only. Not investment advice.</span>
          <span className="mono uppercase tracking-[.14em]">Analysis lives in Telegram</span>
        </footer>
      </div>
    </main>
  );
}

function Router() {
  return (
    // Keep a shared shell (sidebar, navbar) outside the boundary so it
    // survives a page crash.
    <RoutedErrorBoundary>
      <Switch>
        <Route path="/" component={Home} />
        <Route component={NotFound} />
      </Switch>
    </RoutedErrorBoundary>
  );
}

function RoutedErrorBoundary({ children }: { children: ReactNode }) {
  const [location] = useLocation();
  return <ErrorBoundary resetKey={location}>{children}</ErrorBoundary>;
}

function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <TooltipProvider>
        <WouterRouter base={import.meta.env.BASE_URL.replace(/\/$/, '')}>
          <Router />
        </WouterRouter>
        <Toaster />
      </TooltipProvider>
    </QueryClientProvider>
  );
}

export default App;
