import React, { Suspense } from 'react';
import { BrowserRouter, Routes, Route, Navigate } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { AuthProvider, useAuth } from './auth/AuthContext';
import { useMe } from './hooks/useMe';
import Layout from './components/Layout';
import { BackgroundTasksProvider } from './components/BackgroundTasks';
import { ToastProvider } from './components/Toast';
import { HelperProvider } from './helper/HelperProvider';
import { enterpriseRoute } from './ee';

// Lazy-loaded page components for code splitting
const LoginPage = React.lazy(() => import('./auth/LoginPage'));
const SsoCallback = React.lazy(() => import('./auth/SsoCallback'));
const SessionList = React.lazy(() => import('./sessions/SessionList'));
const HomeRoute = React.lazy(() => import('./foryou/HomeRoute'));
const ForYouPage = React.lazy(() => import('./foryou/ForYouPage'));
const SessionDetail = React.lazy(() => import('./sessions/SessionDetail'));
const SearchResults = React.lazy(() => import('./sessions/SearchResults'));
const SettingsPage = React.lazy(() => import('./settings/SettingsPage'));
const HandoffList = React.lazy(() => import('./handoffs/HandoffList'));
const HandoffDetail = React.lazy(() => import('./handoffs/HandoffDetail'));
const HandoffClaimLanding = React.lazy(() => import('./handoffs/HandoffClaimLanding'));
const AdminDashboard = React.lazy(() => import('./admin/AdminDashboard'));
const BillingPage = React.lazy(() => import('./billing/BillingPage'));
const OrgPage = React.lazy(() => import('./org/OrgPage'));
const GroupDetailPage = React.lazy(() => import('./org/groups/GroupDetailPage'));
const ProjectsPage = React.lazy(() => import('./projects/ProjectsPage'));
const ProjectDetail = React.lazy(() => import('./projects/ProjectDetail'));
const MeetingRedirect = React.lazy(() => import('./meetings/MeetingRedirect'));
const TransferInbox = React.lazy(() => import('./transfers/TransferInbox'));
const InvitesPage = React.lazy(() => import('./invites/InvitesPage'));
const TicketInbox = React.lazy(() => import('./notifications/TicketInbox'));
const RemindersPage = React.lazy(() => import('./reminders/RemindersPage'));
const ApprovalsPage = React.lazy(() => import('./approvals/ApprovalsPage'));
const ReviewRequestPage = React.lazy(() => import('./reviews/ReviewRequestPage'));
const HelpPage = React.lazy(() => import('./help/HelpPage'));
const GettingStartedPage = React.lazy(() => import('./onboarding/GettingStartedPage'));
const OnboardingGate = React.lazy(() => import('./onboarding/OnboardingGate'));
const ShareView = React.lazy(() => import('./share/ShareView'));
const PublicLoopShare = React.lazy(() => import('./projects/loop/PublicLoopShare'));
const ReviewLoopsPage = React.lazy(() => import('./projects/loop/ReviewLoopsPage'));
const MarketplacePage = React.lazy(() => import('./marketplace/MarketplacePage'));
const ModerationPage = React.lazy(() => import('./marketplace/ModerationPage'));
const PublishersPage = React.lazy(() => import('./marketplace/PublishersPage'));
const PublisherAnalyticsPage = React.lazy(() => import('./marketplace/PublisherAnalyticsPage'));
const OrgUsagePage = React.lazy(() => import('./marketplace/OrgUsagePage'));

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: 1,
      refetchOnWindowFocus: false,
    },
  },
});

function ProtectedRoute({ children }: { children: React.ReactNode }) {
  const { auth } = useAuth();
  if (!auth) return <Navigate to="/login" replace />;
  return <>{children}</>;
}

function AdminRoute({ children }: { children: React.ReactNode }) {
  const { auth } = useAuth();
  const me = useMe();
  if (!auth) return <Navigate to="/login" replace />;
  if (me.isLoading) return <div className="text-center py-12 text-text-muted">Loading…</div>;
  if (me.data?.tier !== 'admin') return <Navigate to="/" replace />;
  return <>{children}</>;
}

export default function App() {
  return (
    <QueryClientProvider client={queryClient}>
      <AuthProvider>
        <ToastProvider>
        <BackgroundTasksProvider>
        <BrowserRouter>
          <Suspense fallback={<div className="flex items-center justify-center h-screen text-text-muted">Loading…</div>}>
          <Routes>
            <Route path="/login" element={<LoginPage />} />
            <Route path="/sso/callback" element={<SsoCallback />} />
            <Route path="/handoffs/claim/:id" element={<HandoffClaimLanding />} />
            <Route path="/s/:token" element={<ShareView />} />
            <Route path="/share/loop/:token" element={<PublicLoopShare />} />
            <Route
              element={
                <ProtectedRoute>
                  <HelperProvider>
                    <Layout />
                  </HelperProvider>
                </ProtectedRoute>
              }
            >
              <Route path="/getting-started" element={<GettingStartedPage />} />
              <Route path="/" element={<OnboardingGate><HomeRoute /></OnboardingGate>} />
              <Route path="/sessions" element={<SessionList />} />
              <Route path="/for-you" element={<ForYouPage />} />
              <Route path="/search" element={<SearchResults />} />
              <Route path="/sessions/:id" element={<SessionDetail />} />
              <Route path="/projects" element={<ProjectsPage />} />
              <Route path="/projects/:id" element={<ProjectDetail />} />
              <Route path="/meetings/:meetingId" element={<MeetingRedirect />} />
              <Route path="/marketplace" element={<MarketplacePage />} />
              <Route path="/marketplace/moderation" element={<ModerationPage />} />
              <Route path="/marketplace/publishers" element={<PublishersPage />} />
              <Route path="/marketplace/publishers/:publisherId/analytics" element={<PublisherAnalyticsPage />} />
              <Route path="/marketplace/usage" element={<OrgUsagePage />} />
              <Route path="/handoffs" element={<HandoffList />} />
              <Route path="/handoffs/:id" element={<HandoffDetail />} />
              <Route path="/transfers" element={<TransferInbox />} />
              <Route path="/invites" element={<InvitesPage />} />
              <Route path="/inbox" element={<TicketInbox />} />
              <Route path="/review-requests/:id" element={<ReviewRequestPage />} />
              <Route path="/reminders" element={<RemindersPage />} />
              <Route path="/approvals" element={<ApprovalsPage />} />
              <Route path="/review-loops" element={<ReviewLoopsPage />} />
              <Route path="/settings" element={<SettingsPage />} />
              <Route path="/settings/:section" element={<SettingsPage />} />
              <Route path="/settings/billing" element={<BillingPage />} />
              <Route path="/settings/organization" element={<OrgPage />} />
              <Route path="/settings/organization/groups/:groupId" element={<GroupDetailPage />} />
              <Route path="/help" element={<HelpPage />} />
              <Route
                path="/admin"
                element={
                  <AdminRoute>
                    <AdminDashboard />
                  </AdminRoute>
                }
              />
              {enterpriseRoute}
            </Route>
            <Route path="*" element={<Navigate to="/" replace />} />
          </Routes>
          </Suspense>
        </BrowserRouter>
        </BackgroundTasksProvider>
        </ToastProvider>
      </AuthProvider>
    </QueryClientProvider>
  );
}
