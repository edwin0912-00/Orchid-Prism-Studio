import time
import unittest
from health import normalize_quota
from routing import select_route


class RoutingAcceptance(unittest.TestCase):
    def route(self, **extra):
        now=time.time()
        base={'id':'safe','provider':'codex','model':'example-codex-model-a','priority':1,'quota_scope_id':'scope',
              'capabilities':['code'],'permissions':['read'],'data_scopes':['project'],
              'health':{'identity_verified':True,'availability':'available','checked_at':now,
                        'quota':normalize_quota(10,10080,now+3600,now,'scope')}}
        return {**base,**extra}

    def request(self):
        return {'capability':'code','allowed_ids':['safe'],'required_permissions':['read'],'data_scope':'project'}

    def test_public_candidates_do_not_echo_private_route_metadata(self):
        result=select_route([self.route(token='private',api_key='private',nested={'secret':'private'})],self.request(),time.time())
        self.assertEqual(result['route']['id'],'safe')
        self.assertNotIn('private',str(result))
        self.assertEqual(set(result['route']),{'id','provider','model','priority','quota_scope_id'})

    def test_unhashable_route_permissions_and_scopes_exclude_not_crash(self):
        result=select_route([self.route(permissions=[{'bad':'value'}],data_scopes=[{'bad':'value'}])],self.request(),time.time())
        self.assertIsNone(result['route'])
        self.assertEqual(result['exclusions'][0]['reason'],'permission_denied')

    def test_health_exception_text_is_not_returned(self):
        class Exploding(dict):
            def get(self,key,default=None):
                if key=='checked_at':raise RuntimeError('PRIVATE_HEALTH_VALUE')
                return super().get(key,default)
        result=select_route([self.route(health=Exploding())],self.request(),time.time())
        self.assertNotIn('PRIVATE_HEALTH_VALUE',str(result))
        self.assertEqual(result['exclusions'][0]['reason'],'health_error')


if __name__=='__main__':unittest.main()
