import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi, beforeEach } from 'vitest';
import LoginPage from './LoginPage';

const { mockLogin, mockSignup, mockNavigate } = vi.hoisted(() => ({
  mockLogin: vi.fn(),
  mockSignup: vi.fn(),
  mockNavigate: vi.fn(),
}));

vi.mock('./AuthContext', () => ({
  useAuth: () => ({
    login: mockLogin,
  }),
}));

vi.mock('../api/client', () => ({
  signup: (...args: unknown[]) => mockSignup(...args),
  ApiError: class ApiError extends Error {
    status: number;
    constructor(msg: string, status: number) {
      super(msg);
      this.status = status;
    }
  },
}));

vi.mock('react-router-dom', async () => {
  const actual = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  };
});

describe('LoginPage', () => {
  beforeEach(() => {
    mockLogin.mockReset();
    mockSignup.mockReset();
    mockNavigate.mockReset();
  });

  it('renders the updated product identity copy', () => {
    render(
      <MemoryRouter>
        <LoginPage />
      </MemoryRouter>,
    );

    expect(screen.getByLabelText('SessionFS')).toBeInTheDocument();
    expect(
      screen.getByText(/resume work, build project memory, and hand off ai sessions without losing context/i),
    ).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /sign in/i })).toBeInTheDocument();
  });

  it('signup auto-authenticates and navigates to /getting-started', async () => {
    const user = userEvent.setup();
    mockSignup.mockResolvedValue({ raw_key: 'sk_sfs_test123' });
    mockLogin.mockResolvedValue(undefined);

    render(
      <MemoryRouter>
        <LoginPage />
      </MemoryRouter>,
    );

    // Switch to signup mode
    await user.click(screen.getByRole('button', { name: /sign up/i }));

    // Fill in email
    const emailInput = screen.getByPlaceholderText('you@example.com');
    await user.type(emailInput, 'test@example.com');

    // Submit
    await user.click(screen.getByRole('button', { name: /create account/i }));

    await waitFor(() => {
      expect(mockSignup).toHaveBeenCalled();
      expect(mockLogin).toHaveBeenCalledWith(expect.any(String), 'sk_sfs_test123');
      expect(mockNavigate).toHaveBeenCalledWith('/getting-started', { state: { apiKey: 'sk_sfs_test123' } });
    });
  });

  it('opens directly in signup mode when requested by site CTA', () => {
    render(
      <MemoryRouter initialEntries={['/login?mode=signup']}>
        <LoginPage />
      </MemoryRouter>,
    );

    expect(screen.getByText('Create a new account')).toBeInTheDocument();
    expect(screen.getByPlaceholderText('you@example.com')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /create account/i })).toBeInTheDocument();
  });

  it('shows the Server URL field outside the hosted dashboard', () => {
    render(<MemoryRouter><LoginPage /></MemoryRouter>);
    expect(screen.getByText('Server URL')).toBeInTheDocument();
  });

  it('hides the Server URL field on the hosted dashboard and signs in to the hosted API', async () => {
    const user = userEvent.setup();
    const realLocation = window.location;
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...realLocation, hostname: 'app.sessionfs.dev' },
    });
    mockLogin.mockResolvedValue(undefined);
    try {
      const { unmount } = render(<MemoryRouter><LoginPage /></MemoryRouter>);
      expect(screen.queryByText('Server URL')).not.toBeInTheDocument();
      await user.type(screen.getByPlaceholderText('sk_sfs_…'), 'sk_sfs_' + 'a'.repeat(32));
      await user.click(screen.getByRole('button', { name: /sign in/i }));
      await waitFor(() => expect(mockLogin).toHaveBeenCalled());
      expect(mockLogin.mock.calls[0][0]).toBe('https://api.sessionfs.dev');
      unmount();

      render(<MemoryRouter initialEntries={['/login?mode=signup']}><LoginPage /></MemoryRouter>);
      expect(screen.queryByText('Server URL')).not.toBeInTheDocument();
    } finally {
      Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
    }
  });

  it('starts SSO for an org slug and redirects to the IdP authorize URL', async () => {
    const user = userEvent.setup();
    const assignSpy = vi.fn();
    const realLocation = window.location;
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...realLocation, hostname: 'localhost', assign: assignSpy },
    });
    const fetchMock = vi.fn().mockResolvedValue({
      ok: true,
      status: 200,
      json: async () => ({ authorize_url: 'https://okta.example.com/auth?x=1' }),
    });
    vi.stubGlobal('fetch', fetchMock);

    render(<MemoryRouter><LoginPage /></MemoryRouter>);
    await user.type(screen.getByLabelText(/organization slug for sso/i), 'acme');
    await user.click(screen.getByRole('button', { name: 'SSO' }));

    await waitFor(() => expect(assignSpy).toHaveBeenCalledWith('https://okta.example.com/auth?x=1'));
    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/api\/v1\/auth\/sso\/start$/);
    expect(JSON.parse(opts.body)).toEqual({ org_slug: 'acme', client_flow: 'browser' });
    Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
    vi.restoreAllMocks();
  });

  it('shows a friendly message when SSO is not configured for the org (404)', async () => {
    const user = userEvent.setup();
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404, json: async () => ({}) }));
    render(<MemoryRouter><LoginPage /></MemoryRouter>);
    await user.type(screen.getByLabelText(/organization slug for sso/i), 'nope');
    await user.click(screen.getByRole('button', { name: 'SSO' }));
    await waitFor(() => expect(screen.getByText(/not configured for that organization/i)).toBeInTheDocument());
    vi.restoreAllMocks();
  });
});
