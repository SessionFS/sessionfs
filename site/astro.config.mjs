// @ts-check
import { defineConfig } from 'astro/config';
import starlight from '@astrojs/starlight';
import tailwindcss from '@tailwindcss/vite';

export default defineConfig({
  site: 'https://sessionfs.dev',
  integrations: [
    starlight({
      title: 'SessionFS',
      head: [
        {
          tag: 'script',
          content: `(function(){var p=new URLSearchParams(window.location.search);var t=p.get('theme');if(t==='dark'||t==='light'){document.documentElement.setAttribute('data-theme',t);try{localStorage.setItem('starlight-theme',t)}catch(e){}}})();`,
        },
        {
          // Wide tables scroll sideways; make the ones that do reachable by
          // keyboard so they can be scrolled without a mouse (WCAG 2.1.1).
          tag: 'script',
          content: `document.addEventListener('DOMContentLoaded',function(){var m=function(){document.querySelectorAll('.sl-markdown-content table').forEach(function(t){if(t.scrollWidth>t.clientWidth+1){t.setAttribute('tabindex','0')}else{t.removeAttribute('tabindex')}})};m();var r;window.addEventListener('resize',function(){clearTimeout(r);r=setTimeout(m,150)})});`,
        },
        { tag: 'link', attrs: { rel: 'preconnect', href: 'https://fonts.googleapis.com' } },
        { tag: 'link', attrs: { rel: 'preconnect', href: 'https://fonts.gstatic.com', crossorigin: true } },
        {
          tag: 'link',
          attrs: {
            rel: 'stylesheet',
            href: 'https://fonts.googleapis.com/css2?family=Inter:opsz,wght@14..32,400..700&family=JetBrains+Mono:wght@400;500&display=swap',
          },
        },
      ],
      logo: {
        light: './src/assets/logo-light.svg',
        dark: './src/assets/logo.svg',
        replacesTitle: true,
      },
      social: [
        { icon: 'github', label: 'GitHub', href: 'https://github.com/SessionFS/sessionfs' },
        { icon: 'external', label: 'Back to site', href: '/' },
      ],
      sidebar: [
        {
          label: 'Back to Site',
          items: [
            { label: 'Home', link: '/' },
            { label: 'Features', link: '/features/' },
            { label: 'Pricing', link: '/pricing/' },
            { label: 'Enterprise', link: '/enterprise/' },
            { label: 'Terms', link: '/terms/' },
            { label: 'Privacy', link: '/privacy/' },
            { label: 'Report a security issue', link: 'mailto:security@sessionfs.dev' },
          ],
        },
        {
          label: 'Getting Started',
          items: [
            { label: 'Quickstart', slug: 'quickstart' },
            { label: 'Installation', slug: 'installation' },
          ],
        },
        {
          label: 'Core Concepts',
          items: [
            { label: 'CLI Reference', slug: 'cli' },
            { label: '.sfs Format', slug: 'sfs-format' },
            { label: 'Autosync', slug: 'autosync' },
          ],
        },
        {
          label: 'Features',
          items: [
            { label: 'Knowledge Base', slug: 'knowledge-base' },
            { label: 'LLM Judge', slug: 'judge' },
            { label: 'Team Handoff', slug: 'handoff' },
            { label: 'Session Summary', slug: 'summary' },
            { label: 'MCP Server', slug: 'mcp' },
            { label: 'Git Integration', slug: 'git-integration' },
            { label: 'Project Context', slug: 'project-context' },
            { label: 'Project Groups', slug: 'project-groups' },
            { label: 'Meetings', slug: 'meetings' },
            { label: 'Approvals', slug: 'approvals' },
            { label: 'Chat threads', slug: 'chat' },
            { label: 'External contacts', slug: 'contacts' },
            { label: 'Skills Marketplace', slug: 'skills-marketplace' },
            { label: 'Worker Review Loop', slug: 'review-loop' },
            { label: 'Review Loop Guarantees', slug: 'review-loop-guarantees' },
            { label: 'Review Runner', slug: 'review-runner' },
            { label: 'Workflow Templates', slug: 'workflows' },
            { label: 'Evaluations and Lineage', slug: 'evals' },
            { label: 'Lineage Edge Types', slug: 'lineage' },
            { label: 'Session Helper', slug: 'session-helper' },
          ],
        },
        {
          label: 'Platform',
          items: [
            { label: 'Dashboard', slug: 'dashboard' },
            { label: 'For You', slug: 'for-you' },
            { label: 'Organizations', slug: 'organizations' },
            { label: 'Plans & Billing', slug: 'billing' },
          ],
        },
        {
          label: 'Integrations',
          items: [
            { label: 'Cloud Agents (Bedrock, Vertex)', slug: 'integrations/cloud-agents' },
            { label: 'External Agent Orchestration', slug: 'integrations/external-agents' },
            { label: 'CI Integration (Agent Runs)', slug: 'integrations/ci-integration' },
            { label: 'Jira Cloud', slug: 'integrations/jira' },
            { label: 'Confluence Cloud', slug: 'integrations/confluence' },
          ],
        },
        {
          label: 'Deployment',
          items: [
            { label: 'Self-Hosted (Helm)', slug: 'self-hosted' },
            { label: 'Environment Variables', slug: 'environment' },
            { label: 'Metrics Reference', slug: 'metrics' },
            { label: 'Tenancy and Isolation', slug: 'tenancy' },
            { label: 'Service Level Objectives', slug: 'slos' },
          ],
        },
        {
          label: 'Reference',
          items: [
            { label: 'REST API', slug: 'api' },
            { label: 'API Contract and Versioning', slug: 'api-contract' },
            { label: 'Telemetry', slug: 'telemetry' },
            { label: 'Troubleshooting', slug: 'troubleshooting' },
          ],
        },
      ],
      customCss: ['./src/styles/starlight-custom.css'],
    }),
  ],
  vite: {
    plugins: [tailwindcss()],
  },
});
