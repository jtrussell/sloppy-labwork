def can_write_posts(user):
    return user.has_perm('posts.add_post') or user.has_perm('posts.change_post')
